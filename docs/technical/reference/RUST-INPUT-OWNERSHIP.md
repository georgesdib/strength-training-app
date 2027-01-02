# Rust resolver input ownership ledger

**Status:** PR 0 reference and PR 1-5 implementation record for issue [#98](https://github.com/georgesdib/strength-training-app/issues/98), written 2026-12-28, updated 2027-01-01. PR 1 is implemented at input schema v18, PR 2 at schema v19; issue #113 stage 2 removes `lift_group_family` at schema v20, and the ceiling-ownership follow-up derives the exclusion from the back-flare region; PR 3 is implemented at schema v21, the dwell-counter follow-up supplies the adapter's mutable counter at schema v22, PR 4 is implemented at schema v22 and PR 5 at schema v23 (see implementation sections below); schema v25 (2026-12-30) adds the output adapter facts and full VBT target calibration and removes the runtime independent validity guard (the checker stays offline test tooling); schema v26 (issue #137) adds the optional exact load catalogue request/response (below); the read-only context follow-up (issue #145, 2026-12-31) adds a narrow `--context-only` document at the same schema version and the read-only volume follow-up adds a narrow `--volume-only` document (merged in #151, 2026-12-31, merge commit `00f11557`); the read-only weekly spinal cost/cap and continuity-calibration follow-up adds narrow `--spinal-only` and `--continuity-only` documents at the same schema version (merged in #152, 2027-01-01, merge commit `2db86910`); schema v27 (issue #153; merged in #154, 2027-01-01, merge commit `14612330`) adds the output `diagnostics.spinal_week` final-week fact and removes the last Python weekly-spinal derivation from the flag-on prescription build (below); the "Current derivation" column records the pre-PR-1 adapter behaviour. Owner decisions and the cross-repository contract are in [RESOLVER-DECISION-OWNERSHIP.md](https://github.com/georgesdib/strength-app/blob/development/docs/plans/RESOLVER-DECISION-OWNERSHIP.md).

This ledger is the field-by-field audit behind #98. It covers every input field that the
Python adapter derived instead of copying a raw host fact, taxonomy/config projection or
request setting at the pre-PR-1 schema (v16/v17); the current wire schema is v27, which combines the issue #98 PR 1-5 moves with issue #113 stage 2, the ceiling-ownership follow-up, the dwell-counter follow-up and the issue #137 catalogue request. It exists so a derivation moves once: from the adapter to
the Rust core, or is explicitly kept as an adapter fact or permanent adapter step.

## Ownership rule

- **Core derivation:** the adapter exports raw, dated records plus resolved YAML; the core
  derives the value. Anything that selects, fits or derives a value affecting the
  prescription moves here.
- **Adapter fact:** a raw host row, taxonomy/catalogue projection, resolved YAML/config value
  or request structure the adapter already supplies. An on-device adapter would supply the
  same fact from its record/config bundle. It must not contain a second training decision.
- **Permanent adapter:** host state, persistence, entropy and output
  conversion. Not policy. The independent validity checker remains
  offline test tooling, not a runtime gate (owner direction
  2026-12-30).

The three buckets of #98 map as follows: `Core` is core derivation from exported raw facts;
`Adapter fact` is the fact-extraction side of the on-device adapter equivalent (no decisions);
`Permanent adapter` is host plumbing. No field in this ledger is assigned to a Swift or Python
*decision* equivalent.

## Owner decisions (2026-12-28)

- Raw history in the input document: **yes** - bounded, dated rows.
- On-device adapter: **none yet**; this stack is server-side derivation moves plus the contract.
- Deload: core derives trigger and scope; acceptance/deferral/issuance stays adapter state.
- Typed severity derivation and continuity/VBT calibration fits: **move to core**.
- The input document stays in memory only; the snapshot stores the hash and diagnostics, not
  the rows. Fixtures are synthetic.

## Planned stack

| PR | Scope |
|---|---|
| PR 0 | This ledger and the cross-repository on-device adapter contract; no behaviour change. |
| PR 1 | Compact derivations already representable: DUP cycle; continuity gap/anchor; session hinge-day; competition-window top-set resolution; `top_set_would_apply`/`top_set_lift_ineligible`; exposure. **Implemented 2026-12-28, schema v18.** |
| PR 2 | Raw safety facts: injury/flare/back-flare state; eligibility/veto/suitability/injury facts; per-lift injury ceiling; removal of the substitution pre-validation duplicate. **Implemented 2026-12-29, schema v19.** |
| PR 3 | Raw training-history facts: e1RM basis/decay; last-used; load facts/progression evidence; per-lift components; continuity/VBT calibration. Dwell count temporarily core-derived, then returned to adapter state at schema v22. **Implemented 2026-12-29, schema v21.** |
| PR 4 | Raw volume-history facts: volume done/target/band; under-MEV; trim history inputs; scaled spinal spent. **Implemented 2026-12-29, schema v22.** |
| PR 5 | Deload decision trigger/scope; acceptance/deferral/issuance stays adapter state. **Implemented 2026-12-30, schema v23 (issue #125).** |

On-device adapter implementation and conformance is tracked separately in
[StrengthApp#71](https://github.com/georgesdib/StrengthApp/issues/71); the
server-side follow-up tracker
[strength-training-app#126](https://github.com/georgesdib/strength-training-app/issues/126) is closed
(2027-01-01). Its set-cap follow-up
([#155](https://github.com/georgesdib/strength-training-app/issues/155)) is implemented: the core
caps an explicit accessory-only session before any reduction. Still open is deciding when to
retire the flag-off Python resolver
([#156](https://github.com/georgesdib/strength-training-app/issues/156)), which is kept for now.

Each code PR carries a clean-slate schema bump, resolved-YAML fail-fast configuration,
core-owned derivation, independent checker re-derivation, synthetic tests, documentation
updates, bounded raw windows and exporter performance measurement.

## PR 1 implementation (schema v18)

- New raw wire inputs: `calendar` (block start, block-window session/measured date lists, active break intervals, last session, competition date, long-break threshold), raw `undulation` policy (enabled, cycle weeks, layer plans, named schemes, main-only schemes, fallback names, maximal-hinge scheme/allowlist/warning patterns), `session.hinge_day_by_type`, `slots[].allow_top_set`, `settings.competition`, `constraints.top_set.rir_by_scheme`/`default_rir`.
- Removed wire fields now derived by `resolver-core`'s `prepare` pass: `session.hinge_day`, `slots[].dup`, candidate `exposure`/`top_set_would_apply`/`top_set_lift_ineligible`/`continuity`, and `constraints.top_set.top_rir`/`blockers`.
- Core derives the block week from calendar facts (trained ISO weeks, break weeks frozen, long-break step-back), the DUP cycle/plan and per-slot scheme/fallback/exclusion/override/warning facts, the competition window and top-set RIRs, top-set eligibility facts, exposure inputs and the continuity gap/anchor. The exporter emits raw facts/policy only; the independent Python validity checker re-derives the same facts from the raw document; schema v18, fixtures and docs updated.

## PR 2 implementation (schema v19)

- New raw wire inputs: top-level `safety` (bounded symptom rows — entry-age window plus latest dated/known-as-of carry-in per region; latest suitability rating per pool candidate; constraint records matching the pool plus supersession-chain closure; injury-region link policy; load-ceiling values; flare policy with back region, mild/full boundary and erector dose; suitability defaults; pattern registry projection), `slots[].flare_override`, candidate `taxonomy_flags`.
- Removed wire fields now derived by `prepare`: candidate `suitability`/`vetoed`/`veto_reason`/`injury_excluded`/`pattern_disabled`/`injury_regions`/`back_flare_policy`, `load_adjustment.injury_ceiling`, `modifiers.flare`, top-level `back_flare`, `settings.injury_preference.active_regions`.
- Semantics kept distinct: injury state and modifier flare are known-as-of (logged and recorded on/before the date, entry-age limit for active regions); back-flare state/treatment read the dated state. Mild active flare excludes direct links and irritants, full excludes every linked lift; the ceiling caps direct/indirect links of active regions except the region carrying `policy.back_flare`. A veto is a hard-exclude constraint only (lowest constraint id records the reason); cannot-do reports `cannot_do` (owner accepted 2026-12-29: veto = hard-exclude only, eligibility unchanged). Unknown/absent candidate pattern is disabled (fail closed).
- YAML policy added to `config/injuries.v1.yaml`, fail-fast in `InjuryConfig`: `flare_severity.mild_max_level`/`full_min_level`, and `policy.back_flare` marking exactly one region. Structural policy, editable in the web UI (Settings → Injuries, guarded safety, YAML defaults). The load-ceiling values reach both prescription paths; the `flare_severity` boundary and `policy.back_flare` region profile overrides are Rust-core-only, with flag-off Python keeping the YAML boundary and its fixed `low_back` back-flare semantics. Flag-off Python consumers read the same YAML values. The independent `load_ceiling.excluded_regions` field was removed in the ceiling-ownership follow-up.
- Forced substitution: adapter pre-validation deleted. The core runs first; its typed exclusion (or invalid-load-fact refusal, or unknown spinal cost on an otherwise eligible pick) maps to the athlete-actionable error. The prune neutralises the ceiling by stating ceiling policy 1.0/1.0 while keeping the raw rows.
- Exporter performance (synthetic 36-session store, 20 builds, median): 386 ms vs 394 ms on the clean v18 base (noise-level, no regression); document 132,481 vs 131,894 bytes, of which the safety block is 17,064 bytes (0 symptom rows, 100 suitability rows, 0 constraint rows, 11 regions, 34 patterns in that store).

## PR 3 implementation (schema v21)

- New raw wire inputs: top-level `history` — bounded row lists per derivation, each complete for the derivation it feeds, plus resolved policy. `candidate_days` (distinct clean working days strictly before the session, per candidate), `equivalents` (history-equivalent ids in taxonomy order), `e1rm_applicable` (taxonomy projection for every row exercise), `e1rm_sets` (working candidate/equivalent sets inside the e1RM window), `load_sets` (every set from the last PRG-DP-001 `window_sessions` sessions containing a candidate/equivalent, plus the latest working-load carry-in), `lift_sets` (working sets on each candidate group's last working day and in the prior-baseline window before it), `vbt_sets` (velocity-bearing working sets of every VBT-family row in history, not only current pool candidates), `continuity_sets` (every working set at or before the session), candidate `overrides`/`withdrawals` effective at or before the session, and the `e1rm_policy` (window/robust/source/decay), `progression_policy` (PRG-DP-001 params, scope, rep-range tops), `lift_policy`, `vbt_policy` and `continuity_policy` blocks. Extraction resolves record identity only (voided/superseded rows excluded, effective velocity resolved); everything that selects, fits or judges from the rows is core-derived. `settings.load_adjustment` also carries the per-lift component policy (`lift_rir_reference`, `lift_e1rm_tolerance`, `lift_velocity_tolerance`, `lift_prior_window_days`).
- Removed wire fields now derived by `prepare`: candidate `last_choice_date`/`e1rm_basis`/`decay_factor`/`load_fact`/`load_adjustment` (lift components and injury ceiling alike) and `modifiers.continuity_calibration`; `modifiers` is now an empty object. The dwell counter was temporarily core-derived at v21 and returned to adapter state at v22 (see the follow-up below). The forced-amendment prune neutralises per-lift components by stating `history.lift_policy.enabled: false`; a slot with `allow_top_set: false` is the amendment shape whose double progression holds the prior load.
- Semantics: last-used reads distinct clean working days; voided/superseded/session-void working sets no longer count (the previous last-used read leaked them). At v21 the dwell count was temporarily derived as distinct days modulo the target; schema v22 supplies the host's mutable `exercise_dwell_state` counter raw in `history.dwell_counts` (see the follow-up below). Per-lift components and the VBT calibration fallback read full relevant history, aligning with the flag-off compute; the previous exporter judged them over its bounded frame, so a stale lift could export neutral components — a stale lift's components may now reduce a return load, bounded by the load-stack floor and continuity. Decay suspends when the training gap reaches the YAML continuity medium band (the previous hard-coded 28 days, now `continuity_medium_gap_days` in both paths), and the profile `e1rm.decay.*` overrides reach every prescription context (engine, resolver, generator, forced substitution, validity and exporter; they were previously inert in several of them). The flag-off history loads (engine, resolver, generator, forecast and document gather) carry the profile e1RM rep caps too. A load fact's base rounds to the load increment when stated, else the candidate's rounding increment (a non-loadable base previously validated against a compiled 0.01). The pooled VBT fit refuses a singular design rather than issuing a minimum-norm fit.
- Calibration policy: nine VBT fit keys moved to the settings profile/YAML with web UI editors (`vbt.reps_min`/`reps_max`, `vbt.fit_rir_low`/`fit_rir_high`, `vbt.outlier_k`/`outlier_min_group`/`outlier_passes`, `vbt.pooled_min_sets_per_rep`, `vbt.min_distinct_reps`; the schema-v20 ceiling-ownership follow-up removes one key, these nine keys raise the count, and the rep caps below bring the merged registry to 178 at that point, 170 after `DEC-RESOLVER-54` retires eight reference-generator settings), used by the Python calibration and supplied to the core; missing keys fail fast in profile resolution. The continuity bootstrap generator is now the stated SplitMix64 (seeded from YAML) in the Python fit, the core and the checker, replacing NumPy PCG64: exact intervals can differ from the previous fit, method and gates unchanged. The e1RM rep caps moved to thresholds YAML (`load.e1rm_max_reliable_reps`/`load.e1rm_max_usable_reps`, web-UI editable as `e1rm.max_reliable_reps`/`e1rm.max_usable_reps`, profile-resolved into `history.e1rm_policy` and the Python estimate/basis frame; missing or reliable-above-usable fails fast; merged registry 178 at that point). The Epley divisor and the MAD scale remain methodology definitions compiled in, named at their definitions. Set flags travel as a typed name list (`SetFlag`; the stored JSON list is parsed at extraction, unknown names preserved and unjudged, `REPS_TYPO` defined once host-side as `ingest.clean.FLAG_REPS_TYPO`), and `vbt_policy.fit_rir_low/high` are `WorkingRir`-typed (above 5 rejected at decode).
- Exporter performance (synthetic 36-session store, 8 exercises × 4 sets weekly, 20 builds, median): 178 ms vs 223 ms on the clean v19 base; document 500,495 vs 130,142 bytes, of which the history block is 404,800 bytes (1,152 continuity sets, 432 VBT sets, 104 e1RM sets, 40 lift sets, 32 load sets in that store). The document grows with history — continuity and VBT rows are full-history by design — and stays in memory with only its hash/diagnostics snapshotted; real-history size is unmeasured.

## PR 4 implementation (schema v22)

- New raw wire inputs: top-level `volume` — declared-break rows intersecting the union of the under-MEV and exposure windows plus their cancellation closure in both directions, applied-deload (`MOD-DELOAD-001`) dates inside the exposure window, current-ISO-week volume exemptions, the taxonomy projection for every exercise (pattern, configured volume-target key, primary muscles, true taxonomy flags, high-fatigue-spinal gate, taxonomy spinal base cost), and resolved policy: profile-resolved volume policy (window/coverage/accounting/indirect credit/landmarks in policy order/under-MEV weeks/pattern volume keys), budget target arrays in ledger order with the profile-resolved set accounting, exposure thresholds, and spinal costs (rule costs merged with profile overrides) plus excluded patterns. Set rows are not repeated: derivations read `history.continuity_sets` (owner decision, 2026-12-29).
- Removed wire fields now derived by `prepare` (after safety, so injury-blocked groups read the derived active regions): `constraints.spinal.spent`, `constraints.volume.groups[].target_sets`/`done_sets`, `constraints.volume.band_low_total_sets`/`band_high_total_sets`, `under_mev.groups[]` (including `blocked_region` from direct injury links over the projection, first active region in configured order wins), `trims.exposure.signal`/`ratio`/`abstain`/`groups[]`, `trims.mrv.groups[].prior_sets`, and `trims.spinal.week`/`prior_cost`/`prior_mix`. Supplied derived fields are rejected at decode and by the checker. The exporter no longer computes the week panel, landmark report, exposure report, weekly spinal costs or an injury signal; the forced-amendment prune neutralises by stating an unbounded spinal cap (constraint and trim stating the same policy) and a band tolerance too wide to bind, keeping the managed/landmark group lists and raw rows honest.
- Ledger groups are derived, not duplicated: the ordered keys of the required `budget.weekly_target` YAML map are the ledger groups, and the `landmarks` groups are the managed subset (every landmark must be a ledger key; `budget.session_cap.per_pattern` must cover exactly the managed groups). `VolumeConfig` and `BudgetConfig` derive the same ordered sets fail-fast; the exporter supplies no separate key list and the core derives them from the policy arrays (no `keys`/`managed_keys` on the wire). There are no compiled key lists in Python or Rust. The old `DEFAULT_TARGET`/`DEFAULT_CAPS`/compensation/drop-slot code maps are removed: weekly targets (hard and effective), session caps, compensation similarity/slots and drop slots are required YAML input, and missing maps fail fast (owner decision, 2026-12-29).
- Semantics and behaviour fixes: the MRV trim now states profile-resolved landmarks and apply flag (previously the raw document, so profile landmark/MRV overrides were inert flag-on); budget set accounting states the profile-resolved ledger accounting the weekly panel judged by; spinal spent/prior cost use the supplied profile-resolved set/intensity factors (previously rule-YAML factors, so profile factor overrides moved selection charging but not spent), and the constraint/trim cap and factor lists must agree exactly or the document is rejected. Week labels in the under-MEV window are ISO week numbers only, as before. A projection `volume_target_key` of null with a non-null pattern states an unregistered pattern: export does not fail for an unused taxonomy exercise, and a derivation that needs the key rejects the document. The projection `spinal_cost` is the taxonomy base cost only; the core applies the high-fatigue gate, excluded patterns and policy cost overrides. Self-targeting indirect credit is malformed policy (previously skipped). Exposure grouping reads the exported projection taxonomy; the flag-off report reads the shipped taxonomy, so a document-level taxonomy override can make the two group differently.
- Exporter performance (synthetic 36-session corpus store, 1,899 continuity sets, 20 builds, median, same store/date/method on both sides): 90 ms vs 143 ms on the clean v21 base; document 863,878 vs 826,438 bytes, of which the volume block is 38,242 bytes (145 projection exercises, no break/deload/exemption rows in that store). No set rows are added; the time fall is the deleted adapter derivations.

## PR 5 implementation (schema v23, issue #125)

- New raw wire inputs: `deload.policy` (the full resolved trigger policy: master/scheduled/reactive/local enablement, `every_weeks`, consecutive weeks/flares, local scope/lookback/`scope_confidences`) and `deload.schedule` (presentation, issuance id, pending owner-decision overlay, and bounded raw rows: declared breaks that can cover the session or shift the anchor plus their cancellation closure in both directions; postponement and scheduled-decision ledger rows recorded at or before the session date, in ledger order). `safety.symptom_rows[]` gains the attribution fields (`attributed_session_id`/`attributed_exercise_id`/`attribution_confidence`) and its bound unions the local-deload lookback window through the session's next morning; `safety.injury_regions[]` gains `label`, `deload_enabled`, `attribution_scope_enabled` and `min_session_load`; `safety.load_weights` carries the YAML exposure weights; `volume.exercise_projection[]` gains the display `label` for attribution evidence. Set rows are not repeated: the reactive triggers read `history.continuity_sets`.
- Removed wire fields now derived by `prepare` (after safety, history and volume): `deload.applied` and `deload.suggestion`. The core derives the due scheduled occurrence (block anchor, break suppression/re-anchoring, postponement re-anchoring, event identity, window, block week), the pending-deferral presentability and acceptance overlay, deferral reconsiderability by issuance, the spinal consecutive-week trigger, the local regional trigger (latest reading, loaded-exposure run, lookback, staleness, attribution narrowing, region union) and the presentation composition. It returns structured decision/suggestion facts plus a structured `deload_evaluation` diagnostic and no human copy; the adapter composes every reason/warning/suggestion string and remains the only ledger writer. A reactive evaluation that cannot be completed (working sets in or after the earliest judged spinal week that cannot be costed) is a structured failed diagnostic, never a silent negative; the local trigger still evaluates and the prescription may still build.
- Presentation is an adapter fact about who asked, not a decision: `none` (forced/catalogue/exporter-alone builds derive nothing), `issuance` (a real issuance; accepted scheduled applies full and overrides reactive, otherwise reactive applies and a presentable scheduled event is suggested), `preview` (issuance without an issuance id; a deferral is shown), `forecast` (reactive applies, scheduled only suggested while undecided), and `cli_confirmed`/`cli_unconfirmed` (the owner's CLI answer; reactive pre-empts). The pending owner-decision overlay carries an answer whose ledger write lands after a successful build; a queued build freezes the raw schedule rows it was answered under instead of a precomputed decision. The programme header derives read-only deload state flag-on through a one-shot `resolver-cli --deload-only` call over a narrow deload-only document (issue #126 item 1): only the raw rows and resolved policy this derivation reads travel (schedule/ledger rows as above; symptom rows for deload-enabled regions in the lookback window plus the latest carry-in per region; working sets bounded by exercise relevance — high-fatigue/unprojected sets across the whole history for the spinal week count, region-linked sets inside the lookback; projection for high-fatigue/region-linked/performed exercises; spinal cap/factors/costs), the core runs the identical derivation over them, and a missing binary, timeout or core rejection fails clear with flag-off unchanged. There is no daemon, cache or warm job. The narrow document carries the same schema version and introduces no new policy or owner: every field is a slimmed projection of a field above. The intelligence read-only consumers (training overview, programme block summary, weekly review and the `strength://programme/current` resource) are projections of this header and carry no separate deload derivation (issue #145, PR #147). The questions asked before a build (CLI `run` prompt, web prescribe/decision/postpone, iOS and pre-generation plan-request gate) use the same adapter flag-on through `rust_deload.deload_state`/`scheduled_event`, and the web preview reads the build's own suggestion; the owner-decision ledger writes stay adapter work. CLI `deload status` and the web local-deload cards read the `--deload-only` output's `local_standing` rows (regions that qualify even when another decision takes precedence). The forecast stays on the Python path by owner decision (2027-01-01).
- Policy surface: `deload.reactive.local.enabled`/`scope`/`lookback_days`/`scope_confidences` are profile settings with web UI editors alongside the existing scheduled/reactive policy, validated against the stored confidence vocabulary; per-region `injuries.regions.<region>.attribution_scope` (YAML `policy.attribution_scope`, required, `low_back` false as shipped) controls only local-deload attribution narrowing and is read by both paths. Exposure load weights are YAML-only (`load_weights` in `config/injuries.v1.yaml`, formerly code constants 2/1). `deload.scheduled.anchor_required` is retired: there is no anchor-free schedule, and a stored override is dropped on read. All policy is fail-fast with no code defaults; flag-off Python reads the same YAML/profile policy.
- Semantics preserved: scheduled suggestion stays separate from the automatic reactive decision; automatic deloads never apply full; spinal pre-empts local; multiple local regions union; event ids/windows, block week, deferral/issuance reconsideration and issuance consumption are unchanged. Two stated bounds can differ from the old unbounded reads: postponement/decision rows are bounded at or before the session date (a later-dated ledger row no longer reaches a retrospective flag-on build), and the spinal trigger judges costability explicitly (above). The profile spinal-cap override now reaches the flag-on trigger derivation through `constraints.spinal.cap`, as it already reached selection charging; that trigger use is Rust-only, while flag-off Python's reactive deload evaluation still reads the cap from the rule document.
- Exporter performance (synthetic 36-session corpus store, 1,899 continuity sets, 20 builds, median): 98 ms; document 911,730 bytes, of which the deload block is 590 bytes (no schedule rows in that store) and the safety block 15,752 bytes. The growth against the PR 4 measurement (863,878 bytes, 90 ms) is the projection labels and per-region policy fields; no set rows are added.

## Decisions moved after the stack (issue #157, schema v29-v34)

Flag-on, Python states facts and words results; the core decides. `tests/test_rust_ownership_guard.py` fails if a guarded Python decision function runs on a build, swap, addition or edit.

- Swap of a structured item (schema v29): the adapter states the item's set groups without loads (`slots[].group_shape`); the core solves every group load, and the Python shape solver and top-set resize run flag-off only. The phone catalogue check still re-solves the shape in Python.
- An illness recovery choice is a raw request fact (`session_fit.illness_recovery`, schema v31, #157 B4); the core sets the recovery shape. The weekly volume drop is not applied flag-on (#157 B5).
- Velocity target choice (schema v32, #157 C1): each resolved assignment states its targets (rep count, calibration frame, scope, values) and the core applies `vbt.unreliable_exercises` from `history.vbt_policy`. The host only adds provenance and the content-addressed calibration id.
- Verdict and figures (schema v33, #157 C2/C4): each resolved output carries `verdict` (constraint vetoes, suitability warnings, executability issues, session minutes, load stack, summary intensity). The export adds the raw fact `safety.athlete_state_recorded`. An amended plan is judged by `--plan-only` from `review` (stored constraint rows and ratings, item values). The host words the messages and copies the figures. The stale-plan veto recheck at workout start uses the same `review`.
- Rolling emphasis (schema v35): the families, their rotation order and targets, the window, and each session's `family`/`supports` come from `session-types.v1.yaml` (`rotation`); `--schedule-only` receives them and Rust holds no session names. The four identities themselves are still fixed by the Python template loader.
- Item provenance (schema v34, #157 C3): each candidate fact carries `power_work`, and its `e1rm_basis` carries `reference`, `source_sets`, `decay_factor` and `above_typical` (the DEC-E1RM-PLAUS-01 finding; the export adds `e1rm_policy.plausibility`). Evidence references are `set:<session>/<id>`. The host builds items from these and only words them.
- Which session to build comes from the core (`--schedule-only`, issue #157 B2/B3) for the web build and preview, the phone worker and both CLI paths; the adapter sends recent planned types, template pools, raw safety rows and dwell counters. The programme forecast stays on the Python scheduler, with a parity test.
- Warm-ups after a web amendment come from the core (`--plan-only`), including after the athlete's own load change; flag-off builds them in Python.

Starting a workout (web, phone or recovery) asks the core again whether a constraint recorded since the plan was built forbids it (`--plan-only` `review`). If the core cannot answer, the start is refused, with 503 to the phone so it retries; recovery of performed work proceeds when another reason already makes it eligible.

The phone's catalogue check reads the table the core built and computes no loads. Only the older `load-catalogue/v1`, built flag-off, re-solves loads in Python; a web-generated plan can reuse one saved for the same date and session type.

## Read-only context follow-up (issue #145)

- The read-only programme and active-injury context moves off Python through a new `resolver-cli --context-only` mode over a narrow context-only document (`rust_export.build_read_only_context_document`). The document carries only the raw facts the shared `prepare` helpers read: `calendar` (block anchor, block-window session/measured dates, active breaks, last session, competition date, long-gap threshold), raw `undulation` policy, `settings.competition` policy and the bounded `safety` block for symptom/policy facts (no candidate pools, suitability/constraint rows, training-history or volume rows). The core returns typed `block_week`, `dup`, `competition_window`, `active_injury_regions` and `back_flare`; no selection search runs, and the adapter composes every display string. The narrow document shares the current schema version (introduced at v25; v27 now) and introduces no new policy or owner: every field is a slimmed projection of a field above.
- Flag-on consumers: `features.programme.header` (trained week, DUP cycle/plan and the `competition.window` field; the competition date and days-until stay adapter calendar facts), the active-region part of `features.injury_signal.compute` (symptom entries filtered known-as-of and status reconciled from the core; tolerated-session and monitoring/review analytics stay Python display output), the `programme_current` method provenance (the trained week, DUP and competition facts name the core context instead of the Python helpers), and the overview/state `block_week` (from the same core context, reused by the header and injury signal in one request). Active regions and the returned `back_flare` row use the core's known-as-of semantics; the dated back-flare state and per-candidate treatment stay in the full session derivation. Fail-closed through the shared process adapter; flag-off unchanged. The review back-pattern prompt stays a display-only `latest_symptom` read, not a core-owned fact.
- The read-only volume-history follow-up adds a narrow `resolver-cli --volume-only` document (`rust_export.build_read_only_volume_document`) for weekly volume budgets, under-MEV landmarks and exposure facts (merged in #151, 2026-12-31, merge commit `00f11557`). The document carries only clean working sets at or before the date, the bounded break/deload/exemption rows, the volume projection, the resolved ledger/budget/exposure policy, weekly tolerance, under-MEV enablement and bounded known-as-of injury facts (configured regions with direct links plus symptom rows). No candidate pools, slots, dwell, DUP, VBT, deload decision, spinal input or other resolver state travel, and the exporter never calls `build_document`. The core runs the same shared `volume_history` calculations as `prepare` directly over the narrow document — never `prepare::prepare()` — and returns typed weekly-volume, under-MEV and exposure facts. Flag-on `/api/volume`, `/api/exposure`, the progress dashboard, CLI volume reporting, period comparison and the overview method attribution use those facts; Python keeps descriptive analytics only. Fail-closed through the shared process adapter; flag-off unchanged.
- The read-only weekly spinal cost/cap follow-up adds a narrow `resolver-cli --spinal-only` document (`rust_export.build_read_only_spinal_document`) carrying only the current ISO week's clean working sets through the date (set/session/exercise/date/load/reps/RIR/working flag), the classification of the exercises in them (pattern, high-fatigue-spinal gate, taxonomy spinal base cost, e1RM applicability), `max_usable_reps`, the resolved spinal policy (rule costs merged with profile overrides, excluded patterns) and the effective cap/band factors. The core runs the shared `volume_history::weekly_spinal` derivation (`prepare` runs the same function) and returns the week, cost, cap, per-(session, exercise) contributions and unknown-cost exercises; the read-only cutoff includes the date while the prescription path keeps the before-date cutoff. No candidate pools, slots, dwell, DUP, VBT, deload decision or unrelated resolver state travel, and the exporter never calls `build_document`. Fail-closed through the shared process adapter; flag-off unchanged.
- The read-only continuity-calibration follow-up adds a narrow `resolver-cli --continuity-only` document (`rust_export.build_read_only_continuity_document`) carrying every clean working set through the date, e1RM applicability, `max_usable_reps`, the profile-resolved gap cut-points/fixed multipliers and the calibration policy. The core runs the shared `history::fit_continuity` derivation (`prepare` runs the same function) and returns `n_total`, `applied` and the band outcomes; the read-only fit includes the date. No candidate pools, slots, dwell, DUP, VBT, deload decision or unrelated resolver state travel. Flag-on `/api/continuity` and the CLI continuity report use the core fit (the effective profile continuity settings apply; `applied`/`equals_fixed`/`relax_blocked` report as the existing `ok` status), while the `save_allow_relax_fixed` settings write stays adapter-side. Fail-closed through the shared process adapter; flag-off unchanged.
- The weekly spinal cost/cap and continuity calibration items are implemented by the narrow documents above (merged in #152, 2027-01-01, merge commit `2db86910`). Issue #153 (schema v27; merged in #154, 2027-01-01, merge commit `14612330`) then removed the remaining flag-on prescription-path re-derivation: rule evaluation in the Rust build excludes the Python `weekly_spinal_cap` predicate (other verdicts the adapter consumes still evaluate; a caller-supplied result is stripped the same way), and finalisation/validation render the descriptive `spinal_cap` block and `SPINAL_CAP` issue from the core's output `diagnostics.spinal_week` (week, scaled cost at the emitted session's final sets, cap, exposure mix — the shared trim/minimum-gate derivation over prior cost/mix plus final exposures). No input field changes; a missing/malformed fact fails clear with no Python fallback. The Python predicate/helpers remain for the flag-off path; the offline checkers stay independent (`validity.validate_prescription_output` checks a finished prescription, and `rust_validity.validate_output` re-derives `diagnostics.spinal_week` as `spinal_week_mismatch` and must not trust the build's facts). Issue #155 closed the one accepted edge: the accessory-session set cap is now applied in the core, so the cost always describes the prescribed sets. Continuity decision: the Python fit remains for the flag-off engine only, and retrospective model validation remains a Python diagnostic by decision — it re-fits strictly-before prefixes under a reduced bootstrap to judge the fit, a different question from the narrow contract's profile-resolved through-date fit, and never feeds a prescription. A guard test bombs every Python spinal/continuity helper through a flag-on build.

## Issue #113 stage 2 overlay (schema v20)

- Removed candidate and previous-choice `lift_group_family`; the code-owned `summary.LIFT_GROUPS` family map is deleted. Role-quality grouping now uses the materialised volume-target key.
- `volume_target_key` remains an adapter fact, now resolved from the configured `volume_key` per pattern in `config/patterns.v1.yaml` (no code mapping).
- No other #98 ownership changes in that stage; the ceiling-ownership follow-up below changes the safety ceiling representation. PR 3 is implemented above at schema v21, PR 4 at schema v22 and PR 5 at schema v23.

## Ceiling ownership follow-up

- Removed `safety.load_ceiling.excluded_regions`; the core skips `safety.flare_policy.back_region` when deriving per-candidate `load_adjustment.injury_ceiling`. The YAML/profile `load_ceiling.excluded_regions` setting is removed. The effective back-flare region is the single owner, so moving it moves the ceiling exclusion atomically.
- The Python load guard derives the same skip from `InjuryConfig.back_flare_region`; flag-off Python keeps its fixed `low_back` back-flare semantics. The old YAML field fails fast, and the old settings key is rejected; documents carrying the old wire field are rejected by the core and validity checker.

## Dwell-counter ownership follow-up (schema v22)

- `history.dwell_counts` supplies each candidate's raw current `exercise_dwell_state.done_count` from the adapter. The core no longer derives `dwell_count` from `candidate_days` or reduces it modulo the target. Manual counter edits and target-change reconciliations therefore apply to the Rust path exactly as to Python, and imported history does not enter the dwell counter.
- `candidate_days` remains solely the last-used-date input. The seed/draw model is unchanged. Schemas, fixtures, exporter, independent validity checker and docs moved to v23 with PR 5.
- The eight production-dead reference-generator settings (`resolver.tie_break`, `resolver.coverage.*`, `resolver.weights.*`) are retired; the test-only reference generator uses frozen defaults.

## Field ledger

"Current derivation (pre-PR-1)" describes the adapter code before the move. "Target owner" is the
agreed move target; PR 1 rows are implemented at schema v18, PR 2 rows at schema v19, PR 3 rows at schema v21, PR 4 rows at schema v22 and PR 5 rows at schema v23. A dash in the PR column means no
#98 PR (adapter fact or permanent adapter step).

### Document, session and slots

| Field(s) | Current derivation (pre-PR-1) | Target owner | PR |
|---|---|---|---|
| `schema_version` | Exporter constant; core rejects unknown versions | Permanent adapter (wire contract) | - |
| `session.date`, `session.session_type` | Request facts | Adapter fact | - |
| `session.hinge_day` | `session_type` membership in the solver's hinge-session vocabulary | Core, from raw `session_type` plus supplied session-type/YAML mapping | PR1 |
| `slots[].id`, `essential`, `role`, `scheme.sets/reps_low/reps_high/rir_low/rir_high/rest_seconds/load_source/power` | Template/policy/request resolution | Adapter fact (pre-existing finite-pool structure) | - |
| `slots[].scheme.quality_stop` | Slot value or registry default | Adapter fact (config projection; code-defined default flagged) | - |
| `slots[].permitted_patterns` | Policy, registry and taxonomy | Adapter fact (pre-existing structure; out of #98 scope) | - |
| `slots[].dup` | Cycle week, plan, scheme/fallback reps, exclusion/override/warning ids, per-scheme top RIRs | Core | PR1 |
| `slots[].previous_choice` | Last completed same-type plan assignment plus taxonomy projection | Adapter fact (raw plan-state row; on-device equivalent) | - |
| `slots[].candidates[]` membership/order | Template plus catalogue | Adapter fact (finite pool contract) | - |
| `choose_one_groups[]` | Template | Adapter fact | - |

### Candidates

| Field(s) | Current derivation (pre-PR-1) | Target owner | PR |
|---|---|---|---|
| `exercise_id`, `pattern`, `volume_target_key`, `primary_muscles`, `main_lift`, `primary_compound`, `loadable`, `time_based`, `bodyweight`, `direct_erector` | Taxonomy, registry and catalogue lookups | Adapter fact (catalogue projection) | - |
| `spinal_cost` | Base cost from YAML costs/excluded patterns and taxonomy | Adapter fact (config projection; code-defined mapping flagged) | - |
| `selection_tax`, `demands`, `stimulus_rating` | Selection-tax/demand/role-quality config and taxonomy | Adapter fact (catalogue/config projection; stimulus-rating mapping flagged) | - |
| `load_increment_kg`, `rounding_increment_kg` | Threshold increment mapping | Adapter fact (resolved YAML) | - |
| `rir_window` | PRG-RIR-001 per-exercise override or default | Adapter fact (resolved rule config) | - |
| `dwell_count` | Current adapter `exercise_dwell_state` counter (raw; no modulo) | Adapter fact (mutable host state) | v22 (temporarily core-derived at PR3) |
| `last_choice_date` | Last used date before the date from history | Core (bounded raw sets) | PR3 |
| `e1rm_basis`, `decay_factor` | `select_load_base` over bounded history, overrides/withdrawals, history equivalents and decay; YAML windows/decay | Core | PR3 |
| `exposure` | Epley intensity at final DUP reps/RIR plus basis quality/age | Core | PR1 (uses supplied basis until PR3 moves it) |
| `suitability` | Rating mapped to `can_do`/`will_do`/`feels_bad` | Core, from the raw rating | PR2 |
| `vetoed`, `veto_reason` | Stored hard constraints evaluated over candidates | Core, from raw constraint records | PR2 |
| `injury_excluded` | Injury signal plus exclusion links | Core, from raw injury/symptom records | PR2 |
| `pattern_disabled` | Pattern registry and taxonomy | Core, from supplied registry configuration | PR2 |
| `injury_regions` | Active injury signal plus link table and taxonomy | Core | PR2 |
| `top_set_would_apply`, `top_set_lift_ineligible` | Eligible-lift/session-main policy, slot and basis facts, load-fact kind | Core | PR1 |
| `back_flare_policy` | Slot override/essentiality/power, taxonomy and symptom state | Core | PR2 |
| `continuity` | Last-used date plus basis to gap/anchor | Core | PR1 |
| `load_adjustment.injury_ceiling` | Injury signal plus YAML link table/`load_ceiling` and taxonomy | Core | PR2 |
| `load_adjustment.lift_components`, `lift_n_sets`, `lift_last_date` | History plus VBT calibration | Core | PR3 |
| `load_fact` | Shape, prior-load evidence and PRG-DP-001 progression decision from full clean-set history; scheme/taxonomy shape rules | Core | PR3 |

### Constraints

| Field(s) | Current derivation (pre-PR-1) | Target owner | PR |
|---|---|---|---|
| `constraints.required_patterns` | Policy, session type and registry | Adapter fact (pre-existing structure; out of #98 scope) | - |
| `constraints.spinal.cap`, `set_factors`, `intensity_factors` | Profile setting and YAML factors | Adapter fact (resolved config) | - |
| `constraints.spinal.spent` | Scaled spinal cost over prior work in the ISO week from the rule | Core | PR4 |
| `constraints.volume.groups[].target_sets`, `done_sets`, `band_low_total_sets`, `band_high_total_sets` | Weekly volume panel from history, landmarks and profile | Core | PR4 |
| `constraints.volume.tolerance`, `band_min_sets` | Resolved YAML/config | Adapter fact | - |
| `constraints.time_target_minutes` | Athlete profile maximum session time | Adapter fact | - |
| `constraints.top_set.intent`, `backoff_percent`, `fallback_above_rir`, `max_absorbed_rir_bump` | Request override and YAML | Adapter fact | - |
| `constraints.top_set.top_rir`, `blockers.taper` | Competition window from profile/date/settings; top RIR from scheme/competition/settings | Core | PR1 |

### Modifiers and programme/state inputs

| Field(s) | Current derivation (pre-PR-1) | Target owner | PR |
|---|---|---|---|
| `modifiers.flare` | Latest symptom reading known as of the date plus severity mapping | Core, from raw symptom rows | PR2 |
| `modifiers.continuity_calibration` | Fit over full working-set history plus YAML gates | Core | PR3 |
| `undulation` | YAML cycle plus block anchor, resolved to the session plan | Core | PR1 |
| `under_mev.enabled`, `add_sets`, `allow_main_top_up` | Resolved profile/YAML policy | Adapter fact | - |
| `under_mev.groups[]` | Multi-week volume compute, declared breaks, landmarks and injury blocks | Core | PR4 |
| `deload.applied`, `deload.suggestion` | Adapter computes scheduled/reactive/local trigger, scope and suggestion copy; acceptance state comes from the ledger | Core for trigger/scope; acceptance and copy composition by adapter | PR5 (removed from the wire at v23) |
| `deload.policy`, `deload.schedule` | Resolved trigger policy; presentation/issuance/pending overlay; bounded break/postponement/decision ledger rows | Adapter fact (resolved config + raw ledger rows) | PR5 |
| `safety.symptom_rows[].attributed_*`, `safety.injury_regions[].label`/`deload_enabled`/`attribution_scope_enabled`/`min_session_load`, `safety.load_weights`, `volume.exercise_projection[].label` | Attribution facts, per-region deload policy, YAML exposure weights, display labels | Adapter fact (raw rows + resolved YAML) | PR5 |
| `deload.frozen_decision` (v28) | The deload decision stored in the issued plan's resolver snapshot, sent only when one of its items is changed | Core derived it when the plan was built; the adapter returns it unchanged and the core applies the load reduction | #157 A1 |
| `deload.config` | YAML prescription constants | Adapter fact | - |
| `back_flare.level`, `severity`, `on` | Dated symptom state plus severity mapping | Core, from raw symptom rows | PR2 |
| `back_flare.erector_sets`, `erector_dose` | YAML thresholds | Adapter fact | - |
| `trims.exposure.enabled` | Athlete profile opt-in | Adapter fact | - |
| `trims.exposure.signal`, `ratio`, `abstain`, `groups[]` | Exposure report over history and config | Core | PR4 |
| `trims.exposure.max_sets_per_session`, `max_sets_per_item`, `floor_sets` | YAML | Adapter fact | - |
| `trims.mrv.enabled`, `trims.mrv.groups[].group`, `mrv` | YAML landmarks/config | Adapter fact | - |
| `trims.mrv.groups[].prior_sets` | Working sets in the prior 7 days by volume-target key | Core | PR4 |
| `trims.spinal.week`, `prior_cost`, `prior_mix` | ISO week, prior work and scaled cost from the rule | Core | PR4 |
| `trims.spinal.cap`, `set_factors`, `intensity_factors` | Profile and YAML | Adapter fact | - |
| `accessory_shape.slot_patterns`, `history` | Taxonomy patterns and raw dated sets over `pattern_history_days` | Adapter fact; the core picks and fills the accessory session (schema v30, #157 B1) | - |
| `session_fit.technique.*`, `minimum.*`, `time_fit.*`, `accessory_fallback_enabled`, `config`, `protect_top_set`, `e1rm_window_days` | Request interpretation and resolved YAML/profile values | Adapter fact (request/config; no training decision) | - |

### Settings

| Field(s) | Current derivation (pre-PR-1) | Target owner | PR |
|---|---|---|---|
| `settings.dwell.target`, `tau`, `probability`, `exploration_floor` | Resolved settings/YAML | Adapter fact | - |
| `settings.dwell.seed` | Entropy or caller pin | Permanent adapter | - |
| `settings.node_budget` | Profile setting / request override | Adapter fact | - |
| `settings.role_quality`, `eligibility`, `warmup`, `time`, `modifiers`, `load_adjustment` | Resolved YAML/profile settings | Adapter fact | - |
| `settings.injury_preference.enabled`, `level_values`, `region_weights` | Resolved settings/YAML | Adapter fact | - |
| `settings.injury_preference.active_regions` | Active injury signal | Core | PR2 |

### Adapter-only work outside the input document

The owner accepted this list as permanent adapter work on 2027-01-01, together with the
template/pool and catalogue projections described below. The one exception, the
accessory-session set cap in finalisation, moved to the core in issue #155: flag-on, Python
only words the `MOD-MIN-001` warning from `accessory_capped_sets`.

- **Snapshot/seed lookup, stored-seed reuse and entropy:** permanent adapter.
- **Output conversion (`convert`, `_apply_rust_entry`, snapshot metadata and preview/diagnostic
  mapping):** permanent adapter.
- **Independent validity checker (`rust_validity.validate_output`):** offline
  test tooling; it remains independently restated, does not share the
  core's derivation code, and is not on the request path.
- **Substitution pre-validation (`_validate_forced_candidate`):** delete the duplicated eligibility
  mirror; the core returns the typed reason and the adapter maps it to the athlete-actionable
  error (PR2). Forced-slot construction/pruning and request handling remain permanent adapter.
- **Deload acceptance, deferral and issuance ledger:** permanent adapter state; supplied as typed
  facts to the core trigger/scope decision (PR5).
- **Request handling:** top-set intent override, technique/minimum flags, minimum target, seed
  override, forced-slot construction and document pruning: permanent adapter.
- **Post-core pipeline steps outside this input ledger:** VBT target
  calculation is core-owned and returned in `adapter.vbt` (schema v25);
  target stamping, finalisation, persistence and notes not carried from
  the core remain host-side until a separate on-device audit; they are
  not part of #98.

## Audit notes and deliberately out-of-scope boundary

- **Finite-pool/template resolution stays adapter-owned for now.** `slots[].role`, `essential`,
  `scheme` structure, `permitted_patterns`, `choose_one_groups`, `constraints.required_patterns`
  and pool membership/order are the explicit finite-pool input contract. Moving them is not part
  of #98; an on-device host would need to reproduce the same config/template resolution, and that
  is a separate decision.
- **Catalogue/config projections stay adapter facts for now.** `volume_target_key`,
  `spinal_cost`, `selection_tax`, `demands`, `stimulus_rating`, increments
  and `rir_window` are projections of the taxonomy/catalogue and resolved configuration.
  `volume_target_key` is the pattern registry's configured `volume_key` (issue #113 stage 2;
  no code-defined mapping remains for it). `stimulus_rating` and `quality_stop` defaults are
  code-defined mappings and should be reviewed for YAML authority in a separate follow-up;
  they are not moved by this stack.
- **`previous_choice` is host plan state.** It is exported as a raw row plus taxonomy projection;
  the core does not reconstruct a prior prescribed plan from set history. The phone adapter
  would supply it from its own plan record.
- **Calibration fits moved in PR3.** The fit-only inputs (bootstrap seed, gates, VBT fit
  policy) travel in `history`; no adapter-side calibration remains for the resolver input.
  The core now returns the full target ladder in `adapter.vbt` (schema v25);
  the adapter stamps the prescribed item from that result.
- **Finalisation is not in the input ledger.** VBT target calibration is
  core-owned and returned in the output; the adapter stamps targets from it.
  Before an on-device host is built, a separate audit must decide whether any
  of the remaining host-side steps are decision-bearing.

## Conformance and verification

For each code PR:

- Rust unit/property tests for the moved derivation and schema decode.
- Python exporter tests, YAML-mutation fail-fast tests and synthetic fixtures; no real history in
  committed fixtures.
- Offline validity-checker re-derivation remains available as test tooling;
  it is not a request-path gate. No decision parity test may pass by both
  implementations calling the same decision code.
- Exporter latency and document-size measurement for bounded history sections.
- Documentation updates in this ledger, `rust/README.md`, `RUST-RESOLVER-AS-IMPLEMENTED.md`,
  `RUST-VS-PYTHON-RESOLVER.md`, the JSON schemas and fixtures.

When an on-device adapter is scheduled, the same synthetic fixtures must run through the host
adapter. No decision parity test may pass by both implementations calling the same decision
code; an offline independent checker remains optional test tooling.


## Load catalogue (schema v26, issue #137)

The optional `catalogue` request subdocument is adapter-extracted
raw facts only, widened from pool scope to the whole taxonomy
through the same builders and bounds as the plan blocks: static
candidate facts per exercise, equivalents/e1RM-applicability,
override/withdrawal rows effective on or before the session,
latest suitability per exercise, constraint rows matching any
taxonomy exercise/pattern with supersession closure, and the
registry quality-stop wording. No derived fact travels in it.
Working-set history and VBT calibration are not duplicated: the
core reuses `history.continuity_sets` and the plan's derived
calibration. Every catalogue decision — basis/decay, load fact,
safety/eligibility, flare/continuity response, dose, set
cap/delta, VBT target selection — is core-derived in the forced
shape; the adapter stores the returned `load-catalogue/v2`
object verbatim and the client only looks cells up. The Python
catalogue builder is flag-off only (`load-catalogue/v1`) and is
not an oracle for the Rust table.

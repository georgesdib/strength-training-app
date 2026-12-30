# Rust resolver port — plan

> **2026-12-30 authority update.** The owner has directed that, with the
> Rust resolver enabled, the Rust core is the training-decision authority:
> the per-request independent Python validity guard is retired, the core
> returns the candidate facts conversion needs, and the full VBT target
> ladder is computed in the core. Statements below that Python remains
> authoritative, validates every Rust result or falls back on failure
> describe the earlier deferred port and are historical. The active
> cross-repo boundary is
> [RESOLVER-DECISION-OWNERSHIP.md](https://github.com/georgesdib/strength-app/blob/development/docs/plans/RESOLVER-DECISION-OWNERSHIP.md);
> this file's remaining port plan stays deferred.

**Status:** **Deferred 2026-12-18; no work package is active and no Rust work has started.** The standalone Python subset of M0a (validity guard, determinism, error codes, structured decisions) landed 2026-12-18 and remains useful. The on-device engine, the phone-surface decision gate (§12) and the portfolio phone-owned training record data track are deferred too. With no phone-engine requirement left, this server-sidecar port is a performance option only; do not start the remaining plain-data adapter or any later work package unless the owner revives it.
**Branch:** `development` (server repository; small slices, feature-flagged).
**Scope:** Server-only (no iOS change, no public API or contract change): the deferred performance option of a Rust sidecar for the ported document build; cutover would require the rule amendment in §11. The 2026-12-18 phone-hosted direction is deferred; §12 and the portfolio [phone-owned training record plan](https://github.com/georgesdib/strength-app/blob/development/docs/plans/PHONE-TRAINING-RECORD.md) and [contract](https://github.com/georgesdib/strength-app/blob/development/docs/contracts/PHONE-TRAINING-RECORD-CONTRACT.md) are retained as the future design, not active work.
**Approved decisions (2026-12-17; server-sidecar scope):** valid-but-different plans are accepted through the validity guard (§4); stateless sidecar per call; `apply_selection` stays Python; canary starts opt-in over all session types on the non-injury/default-config path. The phone direction that would reopen the selection and rule-evaluation exclusions is deferred (§12).

> **Deferred 2026-12-18 by the owner.** The phone engine and phone-owned training record direction
> are deferred, so the server-sidecar port's only remaining purpose is server prescription-build
> performance. No measured bottleneck justifies it, and no work package is active. The Python-only
> boundary work already landed (pure input document, validity guard, determinism, error codes and
> structured decisions) stays useful on its own. Revisit only with a measured performance need and
> a new owner decision.

**Summary.** The server-sidecar goal is to port the non-selection prescription build reachable from `build_from_inputs` to a stateless Rust sidecar. Python stays the adapter for that host: it gathers data, supplies resolved configuration, owns persistence and caching, validates every Rust result, and falls back on any failure. Rust is compared against Python by safety and validity invariants, not output identity; parallel execution must not change the plan relative to sequential Rust. A short Python enablement phase (M0a, §3.4) precedes the sidecar. **A 2026-12-18 phone direction added a much larger candidate, now deferred by the owner:** the iPhone would run the prescription core itself, with no server and no Python. That host would need everything the build consumes, so the phone-surface closure in §12 is retained only for if that direction resumes. The server-sidecar port is also deferred (2026-12-18); the rest of this plan is retained for if it is revived.

**Progress (2026-12-18):** The standalone Python subset of M0a is implemented on server `development`: the reusable output guard `validate_prescription_output`, explicit hash-seed determinism tests, a cache-free `build_from_inputs` option, and guard/corpus agreement tests. The Option B prerequisites also landed: `RuleContext` indexes `day:` references, and resolver finalists share one rule evaluation through `EvaluationInputs.policy_result`. The extended validity guard (template/assignment structure, required-pattern coverage, accessory set cap and time-floor check) and per-evaluation calibration targets merged deterministically after the search also landed. Stable build error codes and a structured decision payload (`Prescription.decisions` / `decision_payload`) landed too; legacy warnings and notes remain the presentation layer. No Rust port work has started; remaining M0a work is in §6. The owner deferred the on-device engine and the server-sidecar port on 2026-12-18; the phone direction, decision gate (§12) and remaining M0a work are parked.

## 1. Purpose

The boundary work (PRESCRIPTION-CORE-BOUNDARY, complete) made the engine a function of an explicit input document. A sidecar port can therefore skip DB access, config-file loading and the web adapter. The goals:

1. Remove Python's serialisation of CPU-heavy builds: Rust can evaluate candidates and assignments on all available cores and accept concurrent calls.
2. Build faster. Exact speedup is a benchmark result, not a promise in this plan.
3. Keep the migration reversible: switching one feature flag off returns Python-only behaviour.
4. Make the prescription core portable enough for a standalone iPhone to run it (owner direction 2026-12-18; §12). This candidate goal is deferred (2026-12-18).

Non-goals **for the server sidecar**: database reads, history gathering, writes, web/CLI adapters, resolver admin, A/B and shadow tooling, persistence, and changing training policy. Rust consumes resolved policy and settings; it does not introduce or tune them. `apply_selection` (document-capable since `DEC-RESOLVER-48`), rule evaluation and iOS/API changes were also out of scope in the original server-only plan. The phone target that would reopen all three for its own host is deferred (2026-12-18); §12 would require the decision to cover selection, rule evaluation, a phone-side adapter and a phone-side output check.

## 2. Decisions

- **Parity is validity, not identity.** Any plan that passes the guard in §4 is acceptable. Numeric differences are fine; different valid exercise selections, ordering or set prescriptions are acceptable if safe and structurally valid. Differences are logged for review, not treated as failures by default.
- **Integration is a stateless sidecar, one process per call.** Python serialises the input, invokes the binary and reads the result. Python keeps the existing input-digest memoisation; Rust has no cache.
- **Rust receives resolved configuration.** The document carries resolved policy, resolver settings, taxonomy and catalogue, so Rust does not duplicate YAML merging, defaults or env overrides. Loading from disk remains Python-owned.
- **Python validates before returning.** No Rust result reaches a user unless the guard in §4 accepts it. Any Rust error, timeout, crash, schema mismatch or guard rejection falls back to Python and increments a metric.
- **Selection stays in Python (server sidecar).** `apply_selection` and selection-confirmed builds remain on the Python build for all of v1 on the server. The phone host would reopen this (§12); that direction is deferred.
- **Correctness before concurrency.** Port single-threaded with `Send + Sync` types; enable parallel evaluation only after single-threaded output is valid. Parallel Rust output must match sequential Rust for the same input.
- **Rules location is decided: Option B (server sidecar).** Python evaluates the five rule predicates and injects the verdicts/decisions into the ported build; Rust consumes them and enforces the supplied limits. The owner accepted this on 2026-12-18. The rule layer stays single-source in Python, and the §11 exception for the ported build is narrower. The phone has no Python and would reopen this (§12); that direction is deferred.

**Phone target (owner direction 2026-12-18; deferred 2026-12-18).** The iPhone is to prescribe without the server and needs no analytics of its own. The phone is the sole writer of the training record; there is no sync and the owner will not have two writers on the same record. The phone can export its data one way, and the server uses that export for analysis and display. The server remains capable of prescribing and analyzing its own copy. The phone cannot run Python, so rule evaluation and selection cannot stay Python-only for that host.

## 3. Architecture

### 3.1 Flow

1. Python packs the existing `PrescriptionInputs` document with resolved configuration, a schema version and a code version. An unknown schema version is rejected, not guessed.
2. Python spawns the sidecar (document on stdin, result on stdout). The sidecar has no database handle and no network listener.
3. Rust validates the document, runs the ported build and returns the canonical prescription or a typed error code.
4. Python applies the validity guard against the original input and the returned plan. On acceptance the plan is persisted as today; otherwise Python computes the plan and records the fallback reason.
5. Telemetry records path, versions, sidecar latency, rejection reasons and divergence categories. It does not log full health data.

This flow is the server host. A phone host would replace Python's roles with a Swift adapter and a local store; that is outside this implementation and is scoped in §12.

### 3.2 Contracts

- **Input:** the existing input document plus resolved configuration; an explicit schema version; a marker that this is the non-selection surface. This is an internal migration seam, not a published API, and changes are versioned.
- **Output:** the canonical prescription shape and the metadata Python already consumes, plus diagnostics needed for validation. Start with JSON; consider MessagePack only if profiling justifies it.
- **Errors:** stable codes mirroring the current failure categories (input validation, pool generation, assignment search, final integrity, internal). Unknown codes are treated as invalid output.
- **Binary:** versioned with the server release and installed as an executable under the server tooling layout. No exposed port or network service. Deployment docs name the path and pinned toolchain.

**Phone host.** The same document becomes a cross-host versioned contract rather than an internal server seam: the schema, engine version and config version are recorded on each result. The export format and phone local store are not defined here (§12).

### 3.3 Caching

Python remains sole owner of memoisation and its digest. Rust is stateless. Shadow and canary logs record both code versions.

### 3.4 Python enablement (M0a)

The port is preceded by a short Python-only phase that shrinks the Rust surface and makes correctness checkable. It does not change production behaviour.

- **Validity guard extraction.** Implement `validate(inputs, prescription) -> violations` as an independent pure function with adversarial tests. Apply it to Python results in shadow mode before any Rust result is accepted.
- **Plain-data document contract.** Add a versioned adapter that converts the input document to Rust-friendly typed tables and records and back, rather than exposing pandas dtypes, indexes, attrs and object cells. Add round-trip and no-loss tests. Standardise numeric encoding for the contract (f64 plus NaN/inf rules, or tagged decimals) under the accepted rounding tolerance.
- **Rules-location decision.** M0a's recommendation was delivered and the owner accepted Option B on 2026-12-18 (details below): port the registered rule predicates as pure functions over plain data, or keep rule evaluation in Python and inject outcomes (constraint/veto decisions) into the document. Porting is a larger Rust surface and requires the §11 amendment; injection shrinks the surface and keeps policy in Python but leaves less rule evaluation to parallelise. The owner decided Option B for the server sidecar on 2026-12-18; the phone host remains unresolved (§12).
- **Remove shared mutable state.** Candidate evaluations currently append calibration targets to a shared `pending` list; return targets per evaluation and merge them deterministically instead.
- **Error taxonomy and entry points.** Give failures stable error codes; expose a cache-independent build entry point; add a Python CLI/API that consumes the exact JSON document Rust will consume and emits the plan plus guard diagnostics (the parity harness).
- **Determinism pass.** Audit ordering-sensitive set/dict iteration, sort explicitly, and run the golden corpus under multiple `PYTHONHASHSEED` values.
- **Split decisions from prose.** Where practical, separate structured decisions from note/provenance text so Rust can initially return facts while Python renders prose.

Not in scope: rewriting feature computation or the engine layout wholesale. M0a prepares the seam; it does not port logic.

**Phone surface (owner direction 2026-12-18; deferred 2026-12-18).** The phone target enlarges the port candidate beyond M0a. A standalone phone must also run rule evaluation, selection, gather/feature derivation and config interpretation, and check its own output; the Python boundary work above is necessary but not sufficient for that host. Section 12 makes the full phone closure part of the decision gate. The rules-location decision below remains correct for the server sidecar, where Python is present; it does not settle the phone host. This phone-host work is deferred with the engine.

**M0a rules-location decision (2026-12-18): Option B — keep rule evaluation in Python and inject its results into the ported build (server sidecar; phone host deferred in §12).**

Evidence:

- The five predicates take only `(document, rule, context)` and never the candidate assignment. `engine.evaluate` runs once per build before items exist; across the two finalist builds in the benchmark fixture, rule inputs and verdicts were identical. Up to `max_full_evaluations` (4) repeats per resolver build can share one Python evaluation.
- Porting the rule layer is large: `registry.py`, `policy.py`, `context.py` and `loader.py` total about 1,780 lines, plus roughly 550 lines of rule tests. Injection leaves a bounded residual in the prescribe layer: five direct `document.rule(...)` call sites and the weekly-spinal cost arithmetic used for item-level checks, which still have to be implemented in the ported engine.
- Measured on an instrumented 5,616-set synthetic history (ODROID development host, Python 3.13.5, 4 CPUs), one resolver build took about 18 s: the five predicate bodies took about 1.1 s (6 %), rule evaluation including evidence-reference validation took about 5.1 s (28 %, two finalists), and the rest took about 13 s. Most of the evaluation cost was `resolve_reference` for `day:` evidence (624 calls, about 3.9 s), which rebuilds a date set on every call. These are instrumented synthetic figures, not production timings; confirm on a production-shape benchmark before committing.
- One policy implementation stays authoritative in Python, matching the rule-change and configuration workflow. The §11 exception for the ported build is still required, but it is narrower: Rust enforces supplied limits and search arithmetic rather than interpreting rule policy.
- Python prerequisite (landed 2026-12-18): `day:` references are indexed in `RuleContext` (as `set_keys`/`iso_weeks` are), and resolver finalists share one rule evaluation per build. On the same instrumented 5,616-set synthetic history, the build fell from about 18 s to about 13.7 s, and rule evaluation from about 5.1 s to about 0.6 s (one evaluation instead of two).
- Choose Option A (port predicates) only if a self-contained Rust policy engine is a deliberate long-term requirement, or if profiling after that Python fix still shows predicate logic dominating.

## 4. Validity guard and parity

The guard is implemented in Python, independently of Rust's self-checks, and tests the accepted `valid but different` policy. It checks at least:

- the requested session type is preserved and not silently replaced;
- template slot structure and every required-pattern constraint hold;
- no vetoed, injured-region-excluded or unsuitable exercise appears, and injury modifications are represented correctly;
- volume/time bounds, minimum-session rules and the set/scheme constraints enforced by the current pipeline hold;
- exercise ids and catalogue references exist; blocking errors from the current validation path are absent;
- the result is complete and typed: no missing, extra or placeholder fields.

Safety invariants are enforced regardless of accepting different plans: any failure means the plan is never returned.

**Phone host (deferred with the engine).** The Python guard remains the server's acceptance gate. A standalone phone cannot call it, so the phone needs its own independent check of its core's output (or the guard logic on-device) tested against the same corpus. This is part of the §12 closure, not an implementation in this plan. This check is deferred with the phone engine.

**Parity reporting.** Shadow and canary compare guard pass/fail, session type and template, slot and exercise choices, required-pattern satisfaction, injury/veto filtering, fallback and omission notes, and numeric tolerances for loads and volumes. Divergence is categorised: acceptable valid-and-different, invalid, safety failure, Rust error, guard rejection. Only the first is ignored; the rest must be triaged before advancing a stage. Exercise selections are not required to match.

## 5. Rollout

- **Stage 0 — shadow.** Rust runs for the canary scope; Python's result is returned. Only guard results and divergence telemetry matter. No user-visible change.
- **Stage 1 — opt-in canary.** All session types, non-injury/default-config requests, feature flag on for selected requests. Rust results are returned only when the guard accepts. Python fallback on any failure.
- **Stage 2 — opt-in exceptional paths.** Injury modifications, empty-slot pruning, fallback retries, minimum-session changes and other exceptional branches.
- **Stage 3 — default-on** for the ported surface, flag retained as the rollback switch. `apply_selection` remains Python unless separately approved.

Promotion from each stage requires: guard failures and safety divergences triaged and at zero for an agreed window and volume; divergence reviewed and accepted; latency and memory measured; owner sign-off. Rollback is the flag off, with Python deployed and tested throughout.

This rollout is the server sidecar. The phone-host direction is deferred (§12), so no phone-host release is planned.

## 6. Work packages

| WP | Deliverable | Exit gate | Estimate | Tokens |
|---|---|---|---|---|
| M0 — Contract and corpus | Dependency closure from `build_from_inputs`; frozen input/output schemas and error codes; sanitized synthetic corpus and captured Python results for normal, injury, fallback, error and boundary cases; validity-guard specification | Owner approves scope; dependency closure and corpus reviewed | 1–2 weeks | 150–300k |
| M0a — Python enablement (partly done) | Done: reusable output guard; determinism pass; cache-free build entry point; guard/corpus matrix tests; rules-location decision (Option B, accepted 2026-12-18); day-index and shared rule-evaluation prerequisite; extended guard coverage (template/assignment structure, required patterns, accessory cap, time floors); per-evaluation calibration targets merged deterministically; stable build error codes and structured decision payload. Remaining: plain-data document adapter with round-trip/no-loss tests (deferred; not active) | Plain-data round-trip pass; §11 amendment landed | 1–3 weeks | 0.2–0.5M |
| M1 — Walking skeleton | Rust workspace and sidecar binary; Python feature flag/wrapper; schema validation; guard wiring; shadow logging; fallback tests | End-to-end call works; no behaviour change | 1–2 weeks | 200–500k |
| M2 — Foundation | Models/enums, canonicalisation, taxonomy/catalogue, history, input/derived/settings/policy structs, result assembly | Round-trip and corpus deserialisation tests pass | 2–4 weeks | 0.5–1M |
| M3 — Rules and scoring | Evaluator/rules, volume budget, role quality, selection scoring/ranking, fatigue, minimum session, warmup/top-set/load handling | Module tests pass; shadow results guard-valid | 4–8 weeks | 1–2.5M |
| M4 — Generation and search | Generator/candidate pools, beam, resolver orchestration, final build and provenance; full document build | Full ported surface runs in shadow | 4–8 weeks | 1–2.5M |
| M5 — Parity hardening and parallelism | Guard coverage, differential/fuzz tests, error-path parity, benchmarks, rayon enablement, ordered collection, spawn-overhead measurement | Parallel output identical to sequential; speedup and memory measured; divergences categorised | 2–4 weeks | 0.5–1.5M |
| M6 — Shadow, canary, cutover | Stages 0–3, metrics, rollback drill, deployment docs, manifest/index updates | Default-on after a stable window; Python path retained | 2–4 weeks | 0.2–0.6M |

Total: roughly 15–29 weeks of engineering time (about 3.5–6.5 months) and 3–9M tokens after the landed M0a subset. Re-baseline after M0.

The table above is the server-sidecar estimate for the non-selection build. The additional phone surface (§12) is deferred and is not included in this estimate. The plan is deferred (2026-12-18); do not start any work package without a new owner decision and a measured performance need.

## 7. Testing

- Sanitized corpus only; never commit real training exports or personal health data. Build it from fixtures and synthetic histories.
- Port per-module tests; add property and fuzz cases for injury filtering, required patterns, eligibility, minimum-session shape, fallback retry and empty-slot pruning.
- Guard tests include adversarial outputs that must be rejected: a vetoed exercise inserted, a missing required pattern, wrong session type, truncated sets, unknown exercise.
- The plain-data document adapter has round-trip and no-loss tests; the corpus produces identical Python results under multiple `PYTHONHASHSEED` values.
- A no-storage test proves the sidecar cannot reach a database, mirroring the `DocumentView` guarantee.
- Parallel determinism: the same input at 1, 2 and N threads produces identical Rust output.
- Benchmarks: Python versus single-thread Rust versus parallel Rust, including spawn, serialisation and guard cost; measure memory and concurrent calls.
- For the deferred phone target (2026-12-18): the on-device engine's output must pass the phone-side check over the same corpus, and the §12 iOS toolchain spike must prove the Rust library builds, links and can be called from Swift before the decision report is written.
- Documentation: update the manifest, docs index and operations guidance; land the §11 rule change in the portfolio rule and server docs.

## 8. Parallelism

- Fan-out targets in order of measured value: candidate scoring inside the generator; finalist evaluation in the beam (bounded by `max_full_evaluations`); concurrent sidecar calls from Python.
- Shared snapshots are immutable behind `Arc`. No global mutable config/caches, RNG or clock. Collect by index so tie-breaks and error ordering match sequential execution.
- Use `rayon` with a configurable thread count; avoid nested pools and oversubscription. Python currently serialises CPU-heavy builds behind one slot; revise that policy with measurements before Stage 1 so parallel sidecars can overlap.
- One process per call is accepted initially. Measure spawn and serialisation cost in M1/M5; consider a long-lived worker pool only if it dominates.

## 9. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Rule drift, false validity | Independent Python guard; invariant checks; corpus and fuzz tests; divergence telemetry |
| Unsafe plan accepted | Fail closed to Python; guard failures block promotion; adversarial guard tests |
| Sidecar operational failure | Timeout, typed errors, immediate fallback, metrics; versioned binary |
| Resource contention | Thread and concurrency limits; memory benchmarks; revisit the CPU-slot policy with data |
| Config-semantics duplication | Python supplies resolved configuration; schema rejects unknown shapes |
| Private-data exposure | No storage access in Rust; sanitized corpus; no full health data in logs |
| Cache ownership conflict | Rust stateless; Python owns the cache and key |
| Toolchain/deploy fragility | Pin the Rust toolchain; ship the binary as a release artifact; no Rust needed at server runtime |
| Phone target scope underestimated | The §12 closure covers rules, selection, derivation, config interpretation and iOS packaging before any phone estimate; the decision report also prices the Swift alternative |
| Two implementations drift (if the phone uses Swift) | Use the same corpus and guard; record engine/config versions on every result; the decision report prices a shared Rust core against a Swift phone core |
| Phone export mistaken for sync | The owner direction is one-way export with a single writer; no merge, global-ID or conflict design; the server validates and recomputes on import |

## 10. Definition of done

**Owner approval first (plan deferred 2026-12-18).** The owner deferred the on-device engine and this server-sidecar port; this definition of done applies only if the plan is revived. If the owner does not revive it, the plan stays parked as a draft.

- The non-selection build can run through the Rust sidecar behind a flag, guarded by Python validation with automatic fallback.
- Stages 0–3 completed under the rollout gates and default-on, with the Python path retained for rollback and unsupported selection.
- Single-thread and parallel Rust pass the validity corpus; parallel output equals sequential; speedup and memory measured.
- Deployment and operations docs, manifest/index entries, and the rule amendment are landed; no private data in tests or logs.
- If the deferred phone target is later revived, the plan is re-baselined to include the phone surface and acceptance: an on-device engine whose output passes an independent phone-side check over the corpus.

## 11. Required rule change

`AGENTS.md` says Python remains authoritative for prescriptions, loads, sets and training decisions. The server-sidecar port moves calculation for the migrated non-selection path to Rust while Python remains orchestrator and validator. Under Option B (§3.4), Python keeps rule interpretation for the server host: it evaluates the rule predicates and supplies their verdicts/decisions, while Rust performs the ported document build and enforces the supplied limits. Before Stage 1 on the server, the owner must either amend the rule — proposed wording: "Python remains authoritative for rule definitions, rule evaluation and training policy; the Rust engine implements the ported document build using supplied rule outcomes and enforces the supplied limits; Python owns configuration, validation, persistence and fallback." — or keep the port shadow-only. The plan must not proceed to production cutover without that amendment. While the plan is deferred, this amendment is not being pursued and the Python-authoritative rule stands.

**Phone target (owner direction 2026-12-18; deferred 2026-12-18).** The phone has no Python, so the Option B wording cannot apply to it. If the phone target is chosen, the shared core must evaluate the rule documents (or an equivalent on-device evaluator must be specified), the Python adapter is no longer the sole evaluator, and the authority rule must say what the shared core is authoritative for on each host — with the engine and config version recorded on every result. The §12 decision report must include the proposed wording. This is a planning direction, not an accepted rule change. This direction is deferred; no wording change is required while it is parked.

## 12. Phone target and the decision gate (owner direction, 2026-12-18)

**Deferred 2026-12-18.** The owner deferred the on-device engine. The phone-hosted target and the
portfolio phone-owned training record plan and contract are deferred; no work in this section
should start. It is retained as the future design if the engine direction resumes.

**Target.** A fully independent iPhone app that prescribes without the server and needs no analytics of its own. The server stays fully functional: it can prescribe, runs the analysis and data display, and receives phone data by one-way export. There is no sync and no two-writer merge — the owner will never have both the phone and the server writing the same record. Rust remains the intended long-term home of the core, but any port is deferred (2026-12-18). The server authors the config/rules/catalogue; the phone fetches a versioned bundle read-only (bundled copy as fallback), and the existing history is seeded to the phone once. Apart from that one-time seed, no server-created training record or prescription reaches the phone.

**What the phone host needs that the sidecar does not.** The accepted Option B rules decision and the selection exclusion assume Python is present. On the phone it is not: a standalone phone must run everything the build consumes — gather/feature derivation, selection, config interpretation (or consume a server-resolved config bundle) and rule-document evaluation — plus the build, and must check its own output. The Python-side boundary work (M0a) is necessary for the phone but not sufficient. The phone-surface dependency closure is therefore the port-size estimate, not the sidecar closure.

**Record ownership and export.** The phone's local store, the one-time seed, the one-way export, the server importer and the config bundle are the cross-repository data track specified by the portfolio [phone-owned training record plan](https://github.com/georgesdib/strength-app/blob/development/docs/plans/PHONE-TRAINING-RECORD.md) and its [contract](https://github.com/georgesdib/strength-app/blob/development/docs/contracts/PHONE-TRAINING-RECORD-CONTRACT.md). The track is deferred with the phone engine; its cutover requires a phone prescription engine. This plan does not duplicate it.

### 12.1 Work before deciding whether to port

The decision gate is a decision report built from the following; none of it commits to Rust. These steps are deferred and not active.

1. **Dependency closure** of the full phone prescription surface, with modules, functions, line counts and tests: build, gather/derivation, selection, rule predicates, config interpretation/catalogue and the output check.
2. **Plain-data, versioned document contract** (M0a): schemas free of pandas dtypes, indexes, attrs and object cells; round-trip/no-loss tests; stable error codes.
3. **Corpus, guard and acceptance target**: a sanitized synthetic corpus (normal, injury, fallback, error, boundary) with Python-produced expected outputs, a complete validity guard, and a phone-side check. The acceptance target for the decision is that the phone produces a prescription from a corpus input that the server guard accepts.
4. **Determinism and purity** (M0a): hash-seed determinism, pending-sink removal, error taxonomy, decisions split from prose.
5. **iOS toolchain spike**, timeboxed: a trivial Rust library cross-compiled for iOS and called from Swift (UniFFI or the chosen binding), packaged into the app. It proves the toolchain and packaging, not the port.
6. **Decision report**: price the options — a shared Rust core for server and phone; a Swift phone core with the Python server; or no port (the phone stays server-dependent for fresh prescriptions). Use the closure and corpus. The server retains its own prescription capability, and its records stay server-only. The report gates the port; do not start M1 before the owner decides.

**Preliminary iOS compatibility check (2026-12-30).** The Rust core with its Rayon leaf-parallel dependency compiles for `aarch64-apple-ios` and `aarch64-apple-ios-sim`; the normal dependency graph is pure Rust. This is not the toolchain spike: the staticlib/FFI wrapper, Xcode link and Swift call remain untested, and Rayon's global thread count still needs app-level or API-level control. The phone target remains deferred.

### 12.2 Decisions and open questions

The data-track decisions (config ownership and delivery, the one-time history seed, and no server-created training data reaching the phone after the seed) and the data-track open questions are owned by the portfolio plan §2 and §7. This plan keeps the two that affect the port itself:

- **Engine choice.** Rust shared core, Swift phone core, or no port — the §12.1 report.
- **Authority rule wording.** The §11 amendment for the shared core and the phone host.

# Rust resolver port — plan

**Status:** Draft for owner approval; standalone M0a Python subset landed 2026-12-18; rules-location decision accepted: Option B (2026-12-18); day-index and shared policy evaluation landed 2026-12-18; no Rust work started.
**Branch:** `development` (server repository; small slices, feature-flagged).
**Scope:** server-only. No iOS change, no public API or contract change. Introduces a Rust sidecar; cutover requires the rule amendment in §11.
**Approved decisions (2026-12-17):** valid-but-different plans are accepted through the validity guard (§4); stateless sidecar per call; `apply_selection` stays Python; canary starts opt-in over all session types on the non-injury/default-config path.

**Summary.** Port the non-selection prescription build reachable from `build_from_inputs` to a stateless Rust sidecar. Python stays the adapter: it gathers data, supplies resolved configuration, owns persistence and caching, validates every Rust result, and falls back on any failure. Rust is compared against Python by safety and validity invariants, not output identity; parallel execution must not change the plan relative to sequential Rust. A short Python enablement phase (M0a, §3.4) precedes the sidecar: extract the validity guard, establish a plain-data document contract, remove shared mutable evaluation state, and decide where rule evaluation lives.

**Progress (2026-12-18):** The standalone Python subset of M0a is implemented on server `development`: the reusable output guard `validate_prescription_output`, explicit hash-seed determinism tests, a cache-free `build_from_inputs` option, and guard/corpus agreement tests. The Option B prerequisites also landed: `RuleContext` indexes `day:` references, and resolver finalists share one rule evaluation through `EvaluationInputs.policy_result`. No Rust port work has started; remaining M0a work is in §6.

## 1. Purpose

The boundary work (PRESCRIPTION-CORE-BOUNDARY, complete) made the engine a function of an explicit input document. A sidecar port can therefore skip DB access, config-file loading and the web adapter. The goals:

1. Remove Python's serialisation of CPU-heavy builds: Rust can evaluate candidates and assignments on all available cores and accept concurrent calls.
2. Build faster. Exact speedup is a benchmark result, not a promise in this plan.
3. Keep the migration reversible: switching one feature flag off returns Python-only behaviour.

Non-goals: database reads, history gathering, writes, web/CLI adapters, `apply_selection` (document-capable since `DEC-RESOLVER-48`, but still out of scope), resolver admin, A/B and shadow tooling, persistence, iOS/API changes, and changing training policy. Rust consumes resolved policy and settings; it does not introduce or tune them.

## 2. Decisions

- **Parity is validity, not identity.** Any plan that passes the guard in §4 is acceptable. Numeric differences are fine; different valid exercise selections, ordering or set prescriptions are acceptable if safe and structurally valid. Differences are logged for review, not treated as failures by default.
- **Integration is a stateless sidecar, one process per call.** Python serialises the input, invokes the binary and reads the result. Python keeps the existing input-digest memoisation; Rust has no cache.
- **Rust receives resolved configuration.** The document carries resolved policy, resolver settings, taxonomy and catalogue, so Rust does not duplicate YAML merging, defaults or env overrides. Loading from disk remains Python-owned.
- **Python validates before returning.** No Rust result reaches a user unless the guard in §4 accepts it. Any Rust error, timeout, crash, schema mismatch or guard rejection falls back to Python and increments a metric.
- **Selection stays in Python.** `apply_selection` and selection-confirmed builds remain on the Python build for all of v1.
- **Correctness before concurrency.** Port single-threaded with `Send + Sync` types; enable parallel evaluation only after single-threaded output is valid. Parallel Rust output must match sequential Rust for the same input.
- **Rules location is decided: Option B.** Python evaluates the five rule predicates and injects the verdicts/decisions into the ported build; Rust consumes them and enforces the supplied limits. The owner accepted this on 2026-12-18. The rule layer stays single-source in Python, and the §11 exception for the ported build is narrower.

## 3. Architecture

### 3.1 Flow

1. Python packs the existing `PrescriptionInputs` document with resolved configuration, a schema version and a code version. An unknown schema version is rejected, not guessed.
2. Python spawns the sidecar (document on stdin, result on stdout). The sidecar has no database handle and no network listener.
3. Rust validates the document, runs the ported build and returns the canonical prescription or a typed error code.
4. Python applies the validity guard against the original input and the returned plan. On acceptance the plan is persisted as today; otherwise Python computes the plan and records the fallback reason.
5. Telemetry records path, versions, sidecar latency, rejection reasons and divergence categories. It does not log full health data.

### 3.2 Contracts

- **Input:** the existing input document plus resolved configuration; an explicit schema version; a marker that this is the non-selection surface. This is an internal migration seam, not a published API, and changes are versioned.
- **Output:** the canonical prescription shape and the metadata Python already consumes, plus diagnostics needed for validation. Start with JSON; consider MessagePack only if profiling justifies it.
- **Errors:** stable codes mirroring the current failure categories (input validation, pool generation, assignment search, final integrity, internal). Unknown codes are treated as invalid output.
- **Binary:** versioned with the server release and installed as an executable under the server tooling layout. No exposed port or network service. Deployment docs name the path and pinned toolchain.

### 3.3 Caching

Python remains sole owner of memoisation and its digest. Rust is stateless. Shadow and canary logs record both code versions.

### 3.4 Python enablement (M0a)

The port is preceded by a short Python-only phase that shrinks the Rust surface and makes correctness checkable. It does not change production behaviour.

- **Validity guard extraction.** Implement `validate(inputs, prescription) -> violations` as an independent pure function with adversarial tests. Apply it to Python results in shadow mode before any Rust result is accepted.
- **Plain-data document contract.** Add a versioned adapter that converts the input document to Rust-friendly typed tables and records and back, rather than exposing pandas dtypes, indexes, attrs and object cells. Add round-trip and no-loss tests. Standardise numeric encoding for the contract (f64 plus NaN/inf rules, or tagged decimals) under the accepted rounding tolerance.
- **Rules-location decision.** M0a's recommendation was delivered and the owner accepted Option B on 2026-12-18 (details below): port the registered rule predicates as pure functions over plain data, or keep rule evaluation in Python and inject outcomes (constraint/veto decisions) into the document. Porting is a larger Rust surface and requires the §11 amendment; injection shrinks the surface and keeps policy in Python but leaves less rule evaluation to parallelise. The owner decides before M2.
- **Remove shared mutable state.** Candidate evaluations currently append calibration targets to a shared `pending` list; return targets per evaluation and merge them deterministically instead.
- **Error taxonomy and entry points.** Give failures stable error codes; expose a cache-independent build entry point; add a Python CLI/API that consumes the exact JSON document Rust will consume and emits the plan plus guard diagnostics (the parity harness).
- **Determinism pass.** Audit ordering-sensitive set/dict iteration, sort explicitly, and run the golden corpus under multiple `PYTHONHASHSEED` values.
- **Split decisions from prose.** Where practical, separate structured decisions from note/provenance text so Rust can initially return facts while Python renders prose.

Not in scope: rewriting feature computation or the engine layout wholesale. M0a prepares the seam; it does not port logic.

**M0a rules-location decision (2026-12-18): Option B — keep rule evaluation in Python and inject its results into the ported build.**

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

**Parity reporting.** Shadow and canary compare guard pass/fail, session type and template, slot and exercise choices, required-pattern satisfaction, injury/veto filtering, fallback and omission notes, and numeric tolerances for loads and volumes. Divergence is categorised: acceptable valid-and-different, invalid, safety failure, Rust error, guard rejection. Only the first is ignored; the rest must be triaged before advancing a stage. Exercise selections are not required to match.

## 5. Rollout

- **Stage 0 — shadow.** Rust runs for the canary scope; Python's result is returned. Only guard results and divergence telemetry matter. No user-visible change.
- **Stage 1 — opt-in canary.** All session types, non-injury/default-config requests, feature flag on for selected requests. Rust results are returned only when the guard accepts. Python fallback on any failure.
- **Stage 2 — opt-in exceptional paths.** Injury modifications, empty-slot pruning, fallback retries, minimum-session changes and other exceptional branches.
- **Stage 3 — default-on** for the ported surface, flag retained as the rollback switch. `apply_selection` remains Python unless separately approved.

Promotion from each stage requires: guard failures and safety divergences triaged and at zero for an agreed window and volume; divergence reviewed and accepted; latency and memory measured; owner sign-off. Rollback is the flag off, with Python deployed and tested throughout.

## 6. Work packages

| WP | Deliverable | Exit gate | Estimate | Tokens |
|---|---|---|---|---|
| M0 — Contract and corpus | Dependency closure from `build_from_inputs`; frozen input/output schemas and error codes; sanitized synthetic corpus and captured Python results for normal, injury, fallback, error and boundary cases; validity-guard specification | Owner approves scope; dependency closure and corpus reviewed | 1–2 weeks | 150–300k |
| M0a — Python enablement (partly done) | Done: reusable output guard; determinism pass; cache-free build entry point; guard/corpus matrix tests; rules-location decision (Option B, accepted 2026-12-18); day-index and shared rule-evaluation prerequisite. Remaining: plain-data document adapter with round-trip/no-loss tests; remaining guard coverage (template shape, required patterns, volume/time bounds); pending-sink removal; broader error taxonomy; split decisions from prose | Remaining guard coverage and plain-data round-trip pass; §11 amendment landed | 1–3 weeks | 0.2–0.5M |
| M1 — Walking skeleton | Rust workspace and sidecar binary; Python feature flag/wrapper; schema validation; guard wiring; shadow logging; fallback tests | End-to-end call works; no behaviour change | 1–2 weeks | 200–500k |
| M2 — Foundation | Models/enums, canonicalisation, taxonomy/catalogue, history, input/derived/settings/policy structs, result assembly | Round-trip and corpus deserialisation tests pass | 2–4 weeks | 0.5–1M |
| M3 — Rules and scoring | Evaluator/rules, volume budget, role quality, selection scoring/ranking, fatigue, minimum session, warmup/top-set/load handling | Module tests pass; shadow results guard-valid | 4–8 weeks | 1–2.5M |
| M4 — Generation and search | Generator/candidate pools, beam, resolver orchestration, final build and provenance; full document build | Full ported surface runs in shadow | 4–8 weeks | 1–2.5M |
| M5 — Parity hardening and parallelism | Guard coverage, differential/fuzz tests, error-path parity, benchmarks, rayon enablement, ordered collection, spawn-overhead measurement | Parallel output identical to sequential; speedup and memory measured; divergences categorised | 2–4 weeks | 0.5–1.5M |
| M6 — Shadow, canary, cutover | Stages 0–3, metrics, rollback drill, deployment docs, manifest/index updates | Default-on after a stable window; Python path retained | 2–4 weeks | 0.2–0.6M |

Total: roughly 15–29 weeks of engineering time (about 3.5–6.5 months) and 3–9M tokens after the landed M0a subset. Re-baseline after M0.

## 7. Testing

- Sanitized corpus only; never commit real training exports or personal health data. Build it from fixtures and synthetic histories.
- Port per-module tests; add property and fuzz cases for injury filtering, required patterns, eligibility, minimum-session shape, fallback retry and empty-slot pruning.
- Guard tests include adversarial outputs that must be rejected: a vetoed exercise inserted, a missing required pattern, wrong session type, truncated sets, unknown exercise.
- The plain-data document adapter has round-trip and no-loss tests; the corpus produces identical Python results under multiple `PYTHONHASHSEED` values.
- A no-storage test proves the sidecar cannot reach a database, mirroring the `DocumentView` guarantee.
- Parallel determinism: the same input at 1, 2 and N threads produces identical Rust output.
- Benchmarks: Python versus single-thread Rust versus parallel Rust, including spawn, serialisation and guard cost; measure memory and concurrent calls.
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

## 10. Definition of done

- The non-selection build can run through the Rust sidecar behind a flag, guarded by Python validation with automatic fallback.
- Stages 0–3 completed under the rollout gates and default-on, with the Python path retained for rollback and unsupported selection.
- Single-thread and parallel Rust pass the validity corpus; parallel output equals sequential; speedup and memory measured.
- Deployment and operations docs, manifest/index entries, and the rule amendment are landed; no private data in tests or logs.

## 11. Required rule change

`AGENTS.md` says Python remains authoritative for prescriptions, loads, sets and training decisions. This plan moves calculation for the migrated non-selection path to Rust while Python remains orchestrator and validator. Under the accepted rules-location decision (§3.4), Python keeps rule interpretation: it evaluates the five predicates and supplies their verdicts/decisions, while Rust performs the ported document build and enforces the supplied limits. Before Stage 1, the owner must amend the rule — proposed wording: "Python remains authoritative for rule definitions, rule evaluation and training policy; the Rust engine implements the ported document build using supplied rule outcomes and enforces the supplied limits; Python owns configuration, validation, persistence and fallback." — or keep the port shadow-only. The plan should not proceed to production cutover without that amendment.

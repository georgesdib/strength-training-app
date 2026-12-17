# Rust resolver port — plan

**Status:** Draft for owner approval; no work started (2026-12-17).
**Branch:** `development` (server repository; small slices, feature-flagged).
**Scope:** server-only. No iOS change, no public API or contract change. Introduces a Rust sidecar; cutover requires the rule amendment in §11.
**Approved decisions (2026-12-17):** valid-but-different plans are accepted through the validity guard (§4); stateless sidecar per call; `apply_selection` stays Python; canary starts opt-in over all session types on the non-injury/default-config path.

**Summary.** Port the non-selection prescription build reachable from `build_from_inputs` to a stateless Rust sidecar. Python stays the adapter: it gathers data, supplies resolved configuration, owns persistence and caching, validates every Rust result, and falls back on any failure. Rust is compared against Python by safety and validity invariants, not output identity; parallel execution must not change the plan relative to sequential Rust.

## 1. Purpose

The boundary work (PRESCRIPTION-CORE-BOUNDARY, complete) made the engine a function of an explicit input document. A sidecar port can therefore skip DB access, config-file loading and the web adapter. The goals:

1. Remove Python's serialisation of CPU-heavy builds: Rust can evaluate candidates and assignments on all available cores and accept concurrent calls.
2. Build faster. Exact speedup is a benchmark result, not a promise in this plan.
3. Keep the migration reversible: switching one feature flag off returns Python-only behaviour.

Non-goals: database reads, history gathering, writes, web/CLI adapters, `apply_selection` (needs live rule context), resolver admin, A/B and shadow tooling, persistence, iOS/API changes, and changing training policy. Rust consumes resolved policy and settings; it does not introduce or tune them.

## 2. Decisions

- **Parity is validity, not identity.** Any plan that passes the guard in §4 is acceptable. Numeric differences are fine; different valid exercise selections, ordering or set prescriptions are acceptable if safe and structurally valid. Differences are logged for review, not treated as failures by default.
- **Integration is a stateless sidecar, one process per call.** Python serialises the input, invokes the binary and reads the result. Python keeps the existing input-digest memoisation; Rust has no cache.
- **Rust receives resolved configuration.** The document carries resolved policy, resolver settings, taxonomy and catalogue, so Rust does not duplicate YAML merging, defaults or env overrides. Loading from disk remains Python-owned.
- **Python validates before returning.** No Rust result reaches a user unless the guard in §4 accepts it. Any Rust error, timeout, crash, schema mismatch or guard rejection falls back to Python and increments a metric.
- **Selection stays in Python.** `apply_selection` and selection-confirmed builds remain on the Python build for all of v1.
- **Correctness before concurrency.** Port single-threaded with `Send + Sync` types; enable parallel evaluation only after single-threaded output is valid. Parallel Rust output must match sequential Rust for the same input.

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
| M0 — Contract and corpus | Dependency closure from `build_from_inputs`; frozen input/output schemas and error codes; sanitized synthetic corpus and captured Python results for normal, injury, fallback, error and boundary cases; validity-guard specification | Owner approves scope, schema and the §11 amendment | 1–2 weeks | 150–300k |
| M1 — Walking skeleton | Rust workspace and sidecar binary; Python feature flag/wrapper; schema validation; guard skeleton; shadow logging; fallback tests | End-to-end call works; no behaviour change | 1–2 weeks | 200–500k |
| M2 — Foundation | Models/enums, canonicalisation, taxonomy/catalogue, history, input/derived/settings/policy structs, result assembly | Round-trip and corpus deserialisation tests pass | 2–4 weeks | 0.5–1M |
| M3 — Rules and scoring | Evaluator/rules, volume budget, role quality, selection scoring/ranking, fatigue, minimum session, warmup/top-set/load handling | Module tests pass; shadow results guard-valid | 4–8 weeks | 1–2.5M |
| M4 — Generation and search | Generator/candidate pools, beam, resolver orchestration, final build and provenance; full document build | Full ported surface runs in shadow | 4–8 weeks | 1–2.5M |
| M5 — Parity hardening and parallelism | Guard coverage, differential/fuzz tests, error-path parity, benchmarks, rayon enablement, ordered collection, spawn-overhead measurement | Parallel output identical to sequential; speedup and memory measured; divergences categorised | 2–4 weeks | 0.5–1.5M |
| M6 — Shadow, canary, cutover | Stages 0–3, metrics, rollback drill, deployment docs, manifest/index updates | Default-on after a stable window; Python path retained | 2–4 weeks | 0.2–0.6M |

Total: roughly 14–26 weeks of engineering time (about 3.5–6 months) and 3–8M tokens. Re-baseline after M0.

## 7. Testing

- Sanitized corpus only; never commit real training exports or personal health data. Build it from fixtures and synthetic histories.
- Port per-module tests; add property and fuzz cases for injury filtering, required patterns, eligibility, minimum-session shape, fallback retry and empty-slot pruning.
- Guard tests include adversarial outputs that must be rejected: a vetoed exercise inserted, a missing required pattern, wrong session type, truncated sets, unknown exercise.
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

`AGENTS.md` says Python remains authoritative for prescriptions, loads, sets and training decisions. This plan makes Rust the calculator for the migrated non-selection path, even though Python remains orchestrator and validator. Before Stage 1, the owner must amend that rule — for example, Rust implements the document build for the ported surface while Python owns configuration, validation, persistence and fallback — or keep the port shadow-only. The plan should not proceed to production cutover without that amendment.

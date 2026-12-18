# Prescription config injection — plan

**Status:** **closed 2026-12-16.** Proposed 2026-12-13; Slice A and WP7 merged 2026-12-15; Slice B
(WP1b remainder, WP3, WP4) merged 2026-12-16. No open work: the guarantee covers both the
fixed-template and resolver document builds, and production requests still gather at request time
(§2.4).
**Branch:** `development` (server repository). Slice A landed on `prescribe-document-reader` and
WP7 on `resolver-document-replay`, both merged and deleted 2026-12-15; the earlier core-boundary
work landed on `rust-port`, merged and deleted 2026-12-14. Slice B landed on `slice-b-finish`,
merged and deleted 2026-12-16.
**Scope:** server-only. No iOS change, no contract change, no Rust, no behaviour change.
**Predecessor:** [PRESCRIPTION-CORE-BOUNDARY.md](PRESCRIPTION-CORE-BOUNDARY.md) — WP1–WP4
complete; this plan finishes the one deliverable clause that plan left unmet.

**Update 2026-12-18:** `apply_selection` now reads the carried selection documents through
`DocumentView` (`DEC-RESOLVER-48`); statements below that describe exercise selection as
adapter-only are historical on that point. No other claim changes.

## 1. Purpose

The core-boundary work made the prescription engine a function of an explicit input document.
Two of WP3's three deliverable clauses hold:

- **no `conn`** — met. Zero `store.conn` bridges, held by
  `test_the_core_has_no_connection_bridges` with `MAX_BRIDGES = 0`.
- **no clock** — met on the build path.
- **no file reads** — **not met.** A document build still reads `config/` from disk.

This plan closes the third clause: thread the configuration documents through the build so that a
`PrescriptionInputs` document is the *whole* input, not the input plus whatever YAML happens to be
on the machine.

## 2. Why

Two benefits, both real and both narrow. Neither is speed and neither is a bug fix.

### 2.1 Replay fidelity

The core-boundary plan lists "a wrong prescription becomes a replayable JSON file instead of
'reconstruct my database'" as a delivered benefit. It is only half-delivered today. A saved
document replayed on a machine with a different `config/` produces a **different prescription,
silently** — the document pins the database half of the input and not the config half.

After this plan, the same document produces the same prescription anywhere. That is the property
a port needs, and the property a bug report needs to be reproducible. Slice A now also includes
the minimal consumer (WP0: a versioned reader and a `--replay` command), so the property is
exercised by a round-trip test rather than merely asserted.

### 2.2 Guard coverage

The §4.4 import guard covers three modules (`core.py`, `inputs.py`, `canonical.py`) rather than the
package, because 11 files in `prescribe/` reach `utils.paths`. A narrow guard protects the seam
poorly: the boundary can erode anywhere the guard does not look, and the `engine.py` reads below
prove it already has.

After this plan the guard can cover the build path, which is what keeps the boundary from eroding
once this work stops.

### 2.3 What this does not buy

- **No speed.** The build already parses each document once per build via `ConfigBundle`'s
  memoised `yaml_files`; there is no repeated work to remove.
- **No correctness fix in current use.** The ODROID and the MacBook have the same `config/`.
  Nothing is wrong today; what is missing is a guarantee.
- **Not a prerequisite for a port.** A port would supply `config/` from its own resources
  regardless. This is about the *Python* document being self-contained.

### 2.4 Scope of the guarantee

The guarantee is **replayability of a saved document**, not "requests are served from stored
documents". `build_from_inputs` receives the whole input; production request handling still calls
`build_prescription`, which gathers the document from the database and `config/` at request time
(predecessor §5, WP5 superseded). After this plan a saved document can be replayed anywhere and
produce the same prescription; the request path stays a gather-then-build adapter. Registering
that residual limitation is a WP6 deliverable, not a caveat discovered later. A resolver-enabled
document build is now supported too (WP7): the evaluator builds from the view, and the candidate
catalogue, templates and injury-preference travel in the document.

If neither §2.1 nor §2.2 is valued, this should not be built.

### 2.5 Why the remainder was parked — and why Slice B is now done

The guarantee itself is implemented and verified; this section covered Slice B. Nothing *needed*
partially specified documents: a request gathers a fresh document, and the package-wide guard is
already in place after the `paths` conversion, so no consumer needed the remaining fallbacks
converted. None of the conditions below became true.

Slice B was nevertheless implemented on 2026-12-15 at the owner's direction: the fallbacks were
dead on every document path, and converting the entry points keeps them dead as documents and
call sites are added. The value delivered is a uniform entry point per document plus ratchets that
fail if a build path ever reaches a file loader again (§5, WP3, WP4) — not a repaired live read.
One real read was found and closed on the way: a requested structured top set re-parsed the
resolver policy without its template and catalogue documents, so it read `config/` (§5, WP4).

The original conditions were:

- a stored document that predates a field must be built, so a `None` config field has to fail
  loudly or be filled from the document rather than disk;
- a second consumer needs every config document constructible independently of a build;
- a future extraction (for example a port) needs the package's loaders to be pure parsers.

Had the answer stayed no, the fallbacks would have stayed in place: they were dead on a document
build. Slice B removes the dead fallbacks from the build path rather than relying on that.

## 3. Current state

Measured on `9615cccf`; the ambient-read inventory was re-measured with the cold probe on
2026-12-14 (§3.2). These sections are the pre-Slice-B baseline; §5 records what Slice B changed
and what still remains.

### 3.1 The sites

`grep -rn '\.load(\|taxonomy()' strength_coach/prescribe` returns **102** matching lines across
**28** files. Three are not configuration reads (`History.load` in `gather.py`, and
`ResolverSettings.load` in `store_view.py` and `dwell_ab.py`), leaving **99** configuration sites;
five of those are in the §7 tooling, leaving **94** on the build path. The table below counts all
99.

By class:

| Document | Sites | `from_document` exists? |
|---|---|---|
| `SessionTemplate` | 27 | yes, `from_document(session_type, body)` |
| `exercises.taxonomy()` | 26 | yes, `Taxonomy.from_document(raw, overrides)` |
| `ResolverPolicy` | 9 | yes, `from_text` |
| `MinimumSessionConfig` | 8 | yes |
| `BudgetConfig` | 6 | yes, takes `indirect_raw` + `profile_budget` |
| `Schemes` | 3 | yes |
| `WarmupConfig`, `VolumeConfig`, `TechniqueThrottleConfig`, `TaxConfig`, `StressConfig`, `InjuryConfig`, `demands` | 2 each | **`StressConfig`, `InjuryConfig`, `demands` have none** |
| `Thresholds`, `SelectionConfig`, `RoleQualityConfig`, `ExposureConfig`, `DeloadConfig`, `ComparisonConfig` | 1 each | yes |

So 16 of the 19 documents in the table already have a document entry point. Three do not and need
one: `StressConfig`, `InjuryConfig` and the `demands` catalogue. Slice A needs only `StressConfig`;
the other two are Slice B, and their call sites are fallbacks a document build does not reach.
Documents the bundle already carries without a `.load()` site of their own (`undulation`,
`exposure_ratio`, `variants`, `programme_rules`) are converted where the build reads them, in WP4.

### 3.2 The unconditional reads

Most sites are `config or X.load()` fallbacks that a document build never reaches. The rest are
not fallbacks, and this plan's first measurement named only the two `engine.py` loads. A **cold
probe** on 2026-12-14 (gather a document, clear the YAML-parse and taxonomy caches, record every
`yaml_files.load_yaml_file` call during `build_from_inputs`, across all four session types)
finds four documents over six paths on every build:

- `rules/context.py` — `RuleContext._from_history` calls `exercises.taxonomy()`, so the taxonomy
  and its overrides are read while the rule context is assembled
  (`engine.py:1568` → `from_view` → `_from_history`). This is **outside `prescribe/`**, which the
  original scope missed.
- `time_fit.py` — `apply` reaches `MinimumSessionConfig.load()` (`engine.py:1095`).
- `minimum_session.py` — `estimate_minutes` reaches `MinimumSessionConfig.load()` in finalize.
- `features/recent_stress.py` — `compute` and `advisories` keep a `config or …load()` guard, but
  the build passes them no config, so the guard is never satisfied (`engine.py:1222-1223`).
- plus the two `engine.py` sites below, reached on the accessory-session and undulation paths.

The probe is representative rather than exhaustive; it is the inventory tool, and every WP starts
by re-running it. The two `engine.py` reads are still the ones that motivated the plan; the
taxonomy read is why the guard must be cold. WP2 and WP5 close this inventory on the
fixed-template path; the WP6 cold replay test asserts a document build makes **zero** config
reads.

These run on **every** build, which is why the boundary is not currently true. The `engine.py`
reads are also why the static guard alone is insufficient: they reach the file through a class
method and never name `paths`. The taxonomy singleton is why the behavioural guard must run in a
**cold process**: in a warm one the cache hides the read, and the guard would pass with WP5
undone.

### 3.3 The gap in the existing test

`tests/test_prescribe.py::test_a_document_build_needs_no_connection` closes the **store**, not the
**config directory**. It proves the build has no database dependency. It does not prove it has no
ambient one, and it passes today with the ambient reads above intact.

That is the test this plan has to strengthen, not add alongside.

### 3.4 What `ConfigBundle` carries

**28 fields after Slice B**, covering thresholds, volume, volume-indirect, warmup,
minimum-session, role-quality, comparability, selection-tax, technique-throttle, undulation,
variants, programme-rules, the seven feature documents, schemes, exposure-ratio, recent stress,
injury regions, injury preference, the legacy advisory `selection` document, and the three
exact-text documents (`session_types`, `resolver_policy`, `rule_document`).

**Landed after this section was written:** `stress` (WP1a), `injuries` and `injury_preference`
(WP6/WP7), and `selection` (Slice B, optional so an older saved document still parses).
`demands` already lives in `CatalogueInputs` — the demand overlay is folded in at gather time
(`gather.catalogue_inputs`) — so it stays there; a second home would gather the same document
twice and add a drift surface between two frozen copies. The taxonomy and its overrides also stay
in `CatalogueInputs`.

## 4. Target design

No new seam. This plan uses the two that exist.

### 4.1 The pattern, already established

Every converted document follows the shape the core-boundary work used for `ResolverPolicy`:

```python
@classmethod
def from_document(cls, raw: Mapping[str, Any], *, source: Path | None = None) -> X:
    """Build from an already-parsed document. `load` delegates here so the two paths cannot
    validate differently."""

@classmethod
def load(cls, path: str | Path | None = None) -> X:
    source = Path(path or paths.thing_yaml())
    return cls.from_document(yaml_files.load_yaml_file(source), source=source)
```

`from_document` is pure; `load` is the file-reading adapter. Callers that already hold a document
call `from_document`; callers that do not call `load` and are unchanged.

**The `load` body must delegate.** Two independent parsers is how `ResolverPolicy.load` and
`from_text` drifted far enough to need a test patch in two places.

### 4.2 Reaching the build

The build path already threads `config`, `features`, `budget`, `resolver_settings` and
`catalogue` from `PrescriptionInputs`. This plan adds nothing new to that plumbing; it converts
the *call sites* inside the build to read from what is already threaded.

Two mechanisms, in this order of preference:

1. **`config` is already in scope** — the common case. `X.load()` becomes
   `X.from_document(config.x)`. No signature change.
2. **`config` is not in scope** — the module is a leaf that the build calls without threading
   config (e.g. `summary.py`, `constraints.py`). Add an optional trailing `config: ConfigBundle |
   None = None` keyword, keeping the existing parameters positional and unchanged. When it is
   `None`, the current `load()` path runs, so every non-build caller is untouched.

The `StoreView` conversion used exactly this shape (`store` threaded, `*_from_store` variants
added, conn-facing adapters kept). It works and it does not break callers.

### 4.3 Taxonomy

`utils.exercises.taxonomy()` is a process-wide `lru_cache(maxsize=1)` singleton called 26 times
inside `prescribe/` and ~76 times outside it, including the web UI.

**Decision: inject one built `Taxonomy` per document build; the shared util keeps its singleton.**
`CatalogueInputs` stays raw documents — its mappings are already the fingerprint surface, and a
live object in a frozen document would duplicate that surface and shift the hash. The build
constructs `Taxonomy.from_document(catalogue.taxonomy, catalogue.overrides["taxonomy"])` once, in
`build_from_inputs`, and threads that instance to the 26 in-`prescribe/` call sites; leaf modules
without the inputs in scope take the same optional trailing `taxonomy: Taxonomy | None = None`
keyword §4.2 establishes for `config`, and fall back to `exercises.taxonomy()` only when none is
supplied. The util is not modified, so non-`prescribe/` callers (including the web UI and the
exercise writer) are unaffected. The seam also crosses into `rules/context.py` — the probe's
actual read — through a new optional `entities` argument on `RuleContext.from_view` and
`_from_history`; the rule context stays a pure function of its arguments.

One construction per build, not 26: the alternative — each site calling `from_document` itself —
would re-parse and re-merge a large catalogue repeatedly inside one build. WP5 measures the
single construction; if it is material against a 2.5 s build, memoise it in the adapter keyed by
the catalogue digest, never in the core. A test asserts the injected instance is structurally
equal to `exercises.taxonomy()` for the shipped documents, so the two paths cannot diverge on
overrides.

## 5. Work packages

The plan is split into two independently valuable slices. Only Slice A is needed for the
guarantee; Slice B is consolidation and depends on it. **Both are now implemented.**

| Slice | Packages | Effort | Delivers |
|---|---|---|---|
| **A — close the file-read clause** | WP0, WP1a, WP2, WP5, WP6 | ~8–10 days | a document build reads nothing from `config/`; a versioned reader and `--replay`; schema v7; the cold round-trip and replay-direction tests |
| **B — uniform entry points (implemented 2026-12-15, merged 2026-12-16)** | WP1b, WP3, WP4 | ~5 days | every document constructible without disk; the build-path call sites use the supplied document, with `load()` kept only as the adapter/tooling fallback; a full-document ratchet proves no build path reaches a file loader. The fallbacks are also **None-only** (Slice B-lite, 2026-12-15) |
| **C — resolver replay (WP7, implemented)** | evaluator view seam, policy reuse, document catalogue/injury-preference | ~4–6 days | resolver-enabled document builds replay; LIM-81 closed |

Slice A converts only the reads the cold probe reaches (§3.2): taxonomy, minimum-session, stress
and the two `engine.py` sites. It does **not** need WP3 or WP4: a document build supplies `config`,
so those fallbacks are never reached. It also builds the smallest reader that can exercise a saved
document (WP0), because without one the guarantee has no acceptance test beyond an in-process
object. The earlier ~11–12 day figure was the whole plan; the slices are ~8–10 and ~5 days.

**Slice B-lite landed 2026-12-15:** every `config or X.load()` fallback in the package is now a
`None` check, so an empty or partial document cannot trigger a file read.
`test_a_partial_document_never_falls_back_to_config_files` poisons the readers and sets every
`ConfigBundle` field to an empty value in turn. It did **not** convert an entry point: the fallback
was still a file read whenever the parameter was `None`.

**Slice B landed 2026-12-15 and merged 2026-12-16:** the WP1b entry points, the WP3 template
sites and the WP4 document sites below. Its acceptance test is
`test_a_full_document_build_calls_no_config_file_loader`: with every `ConfigBundle` field present
it poisons the readers and every configuration `load`, then builds the option matrix (plain,
minimum session, technique throttle, structured top set, projected items) for all four session
types. One live read was found by that matrix and closed: a requested top set parsed the resolver
policy without its template and candidate-catalogue documents (WP4).

What remained at that measurement on the merged tree: **56** `.load(` call sites in `prescribe/`,
none on a document build path. 19 of them are adapter or §7 tooling (`summary`, `demand_scope`,
`catalogue.build_catalogue`, `shadow`, `fatigue_selection`, `evaluator_ab`, `dwell_ab`,
`volume_settings`, `gather`'s `History.load`, `store_view`'s `ResolverSettings.load`), five were
`selection.select` (then adapter-only by design; since 2026-12-18 the selector reads through the
view too — `DEC-RESOLVER-48`) and 32 are optional-parameter fallbacks that every build-path
caller satisfies — the shape §4.2 mechanism 2 prescribes.

### WP0 — Document contract, reader and replay command (Slice A, 2–3 days)

The guarantee is unverifiable without something that reads a document back: today the guard builds
an in-process object, so nothing exercises the saved file. WP0 adds the smallest consumer that
makes the property usable.

- **Contract.** The document rendered by `core.py` is the versioned on-disk format. It is internal,
  not a published schema: an unknown `schema_version` is rejected with an explicit error and there
  is no cross-version migration. Record that in `inputs.py`.
- **Immutability.** Construction freezes every container the document owns: mappings become
  `MappingProxyType`, lists and sets become tuples and frozensets, recursively. The pandas frames
  cannot be frozen, so `HistoryInputs` and `DerivedInputs` own private `copy(deep=True)` copies and
  the core treats those copies as read-only; the value objects the adapter computes (statuses,
  signals, reports) are carried as read-only values by the same contract. This is what makes the
  fingerprint describe the build input rather than a structure a caller can still edit through a
  retained reference. The canonicaliser already encodes list and tuple alike, so the fingerprint
  does not move; the replay codec preserves container kind, so a document saved before this change
  normalises list containers to tuples when it is loaded and saved again. Build output that carries
  a frozen value (the cadence report reaches `notes["test_cadence"]`) is unwrapped to plain data at
  that boundary, so a stored plan is JSON and cannot alias the document. No `SCHEMA_VERSION` change:
  the shape a reader sees is unchanged.
- **Reader.** `PrescriptionInputs.from_json` / `loads` restores every dataclass, the tagged
  mappings and the two pandas frames. The frames must round-trip with their dtypes, NA semantics
  and index: `date` and `occurred_on` as `datetime64`, `is_working_set` as `bool`, integer columns
  as `int64`, missing numerics as `NaN` (not `None`), strings as objects. `canonical.py` already
  records the dtype metadata for hashing; the decoder consumes it. A generic dict-to-frame
  conversion is not enough — dtype loss breaks `.dt`, boolean masks and `.between`, and can change
  edge-case arithmetic silently.
- **Round-trip test.** Gather → render → in a **fresh subprocess** with an empty temp config
  directory → parse → build. Assert a byte-identical prescription and equal frame dtypes to the
  in-process build. This becomes Slice A's acceptance test, not the in-process guard alone.
- **Command.** `--save-document FILE` writes the gathered document; `--replay FILE` builds from a
  saved document and prints the prescription; `--pretty` still applies. It is a developer
  diagnostic, not an API.

Not in WP0: removing pandas from the engine (a separate rewrite, §7), or a stable public schema.
The reader accepts v6 until WP6, when the version moves and v6 documents are rejected.

**Implemented 2026-12-15 on `prescribe-document-reader`:** `document.py` (versioned codec
preserving mapping order, container kind, dataframe dtypes/index and missing-value kinds),
`PrescriptionInputs.from_json`/`loads`/`save`/`load`, both CLI flags, and round-trip tests in
`tests/test_prescribe_core.py` (16 passed, `ruff` clean). The round-trip test runs with `config/`
present; the config-directory-unavailable half remains WP6's acceptance gate. Not merged.

### WP1a — The `stress` entry point (Slice A, 0.5 day)

- `features/recent_stress.StressConfig.from_document`; `load` delegates, as §4.1 requires.
- Add `stress` to `ConfigBundle`.

That is the only entry point Slice A needs: the probe's two stress reads in
`_finalize_prescription` are then supplied from the document.

**Implemented 2026-12-15 on `prescribe-document-reader`:** the classmethod and delegating
`load`, the optional `stress` bundle field (defaulted so pre-WP1a v6 documents still parse),
the gather entry, and the path-agreement parametrisation. `ConfigBundle` reached 25 fields;
WP6 adds `injuries` (26) and the programme cache goes cold once, as §10 Q3 records. Evidence: 44
document/bundle/cache tests, 16 core tests, 27 golden and the resolver-golden suite passed;
`ruff` clean.

### WP1b — The remaining entry points (Slice B, 0.5 day, implemented 2026-12-15)

- `features/injury_signal.InjuryConfig.from_document` — **landed in WP6/WP7**: it builds from the
  raw mapping with the injected taxonomy, and the `injuries` and `injury_preference` bundle
  fields landed with it.
- `features/demands` — a `from_document` for the `DemandCatalogue`, which is module-level today.
  **Landed in Slice B.**

Each `load` delegates. Tests assert `from_document(load_raw())` equals `load()` for the shipped
documents, which is the only way to prove the two paths agree.

**Add to `ConfigBundle` in Slice B:** `selection` only; `injuries` and `injury_preference` have
already landed. `demands` stays in `CatalogueInputs` (§3.4). `SCHEMA_VERSION` is
`prescription-inputs-v7` (WP6) and Slice B does not move it again.

**Implemented 2026-12-15:** `DemandCatalogue.from_document(merged, *, digest, source,
overlay_path, taxonomy)` with the merge, digest and file reads moved to a `read_document` adapter
helper that returns exactly the entry point's arguments. `load` is now that helper plus the
classmethod, so the two cannot validate differently. No build site reads the catalogue yet: the
consumers (`fatigue_selection`, `injury_preference`, the web UI, the CLI) are adapter/tooling, so
this is the entry point the next consumer gets rather than a converted read. `ConfigBundle.selection` is an optional
field gathered from the registered `selection` key (`config_io` already mapped it). At the time it
was carried for completeness because exercise selection stayed adapter-only; since 2026-12-18 the
selector reads it through the view too (`DEC-RESOLVER-48`). Evidence: 27 golden and
18 resolver-golden hashes unchanged; `test_the_demand_catalogue_from_document_matches_load` and
`test_the_selection_document_from_document_matches_load` compare both entry points on the shipped
documents. The `selection` field makes the programme fingerprint move once, as §10 Q3 records.

### WP2 — The unguarded reads (Slice A, 2 days)

The whole boundary hinges on these; do them first, and pin each conversion with a ratchet that
fails if the site calls `load()` again.

- `engine.py` accessory-cap `MinimumSessionConfig.load()` → `from_document(config.minimum_session)`.
- `engine.py` undulation `Schemes.load()` → `from_document(config.schemes)`.
- `time_fit.apply` → take the minimum-session document (optional trailing
  `config: ConfigBundle | None = None`, `load()` only when it is `None`).
- `minimum_session.estimate_minutes` → the same.
- `features/recent_stress.compute` and `advisories` → the build passes `config.stress`; the
  functions keep their `None` fallback for non-build callers.

Run the cold probe (§3.2) at the start and end of this WP: it, not this list, is the scope
authority, and any read it still finds is converted here. Then strengthen
`test_a_document_build_needs_no_connection`: besides closing the store, it must assert the
converted sites receive their document rather than calling `load()` — stub the `load`
classmethods to raise and let the same build run. The full "config directory unavailable" guard
cannot go green yet, because the taxonomy read lands in `rules/context.py` and is WP5's; that
guard is WP6's acceptance test, run cold (§8).

**Implemented 2026-12-15 on `prescribe-document-reader`:** the two `engine.py` sites, both
minimum-session paths (`time_fit.apply`, `estimate_minutes`) and the two stress reads now take
the document. The cold probe after the change shows only the taxonomy read remains, which is
WP5. The boundary test now stubs `MinimumSessionConfig.load`, `Schemes.load` and
`StressConfig.load` and fails if any converted site falls back to disk.

### WP3 — `SessionTemplate` (Slice B, 2 days, 27 sites)

The largest single group and the one with the exact-text requirement, so it gets its own phase.
`ConfigBundle.session_types` already holds the document body as text; `from_document` already takes
it. This is mechanical but wide.

**Hazard:** `SessionTemplate.load` is patched in tests. `from_document` must be patched too, the
way `_without_required_patterns` already does for `ResolverPolicy` in
`tests/test_resolver_wiring.py`. Expect the same for any test that stubs a template.

**Implemented 2026-12-15; merged 2026-12-16.** No test stubs `SessionTemplate.load`, so no fake
signature changed. Every site that runs with the view in hand now builds from
`store.config.session_types`: the schedule availability checks, `minimum_session.build_resolver_shape`
and `build_accessory_template` (now taking optional `body`/`entities`), the generator's session
state and candidate pools (which also pass the document to `templates.all_rep_ranges` instead of
letting it read four files), and `volume_budget.template_rows`' accessory branch.
`SessionTemplate.load` was down from 27 sites to 16 at that point; since 2026-12-18
`selection.select` reads `store.config.session_types` too (`DEC-RESOLVER-48`), leaving 15. The
remaining sites are adapter/tooling: `summary` and `demand_scope` (docs renderer and CLI),
`catalogue.build_catalogue` (connection-based), `fatigue_selection.suggest` and `shadow` (tooling),
`evaluator_ab`/`dwell_ab`, `resolve_replacement` (mid-session swap through a connection), the
`all_rep_ranges(body=None)` helper that tooling calls without a document, and the optional-body
fallbacks in `minimum_session` and `volume_budget.template_rows`. Each is the fallback the plan
permits, not a build-path read.

### WP4 — The remaining prescribe documents (Slice B, 2–3 days)

`Thresholds`, `MinimumSessionConfig`, `RoleQualityConfig`, `ComparisonConfig`, `SelectionConfig`,
`TaxConfig`, `TechniqueThrottleConfig`, `WarmupConfig`, `Undulation`, `Schemes`, `VolumeConfig`,
`BudgetConfig`, `ResolverPolicy`, and the feature documents the build reaches (`deload`, `decay`,
`calibration`, `continuity`, `fatigue`, `test_cadence`, `exposure`, `exposure_ratio`).

Grouped by module so each commit is one module, and the golden test runs after each. Deferred with
Slice B: a document build supplies `config`, so these fallbacks are dead on the document path;
their value is removing the silent fallback for partial or future documents.

**Implemented 2026-12-15; merged 2026-12-16.** Converted to the supplied document: the budget and
schedule reads in `volume_budget` (`plan_drop_from_store`, `report_from_store`,
`week_panel_from_store`, `apply_from_store` now take the view's resolved `BudgetConfig` and
documents instead of calling `BudgetConfig.load(conn=…)`), `role_quality.snapshot` (optional
`config`/`tax_config`/`entities`, passed by the evaluator from its bundle), the resolver's
default minimum-session target (`resolver._minimum_session_config`), and the generator's policy
lookup (`_policy_for_store`/`_candidate_catalogue_for` now on both the session-state and
candidate-pool paths). **One live read was found and closed:** `_apply_top_set_stage` parsed the
resolver policy with `ResolverPolicy.from_text(config.resolver_policy)` and no template or
candidate-catalogue document, so every requested structured top set read `session-types.yaml` and
`variants.v1.yaml` from disk. It now passes `templates_body`, `catalogue_document` and the view's
entities; the golden cases that request a top set are byte-identical and the full-document ratchet
now covers `top_set_intent` preferred and required.

The remaining `None`-parameter fallbacks stay by design (§4.2 mechanism 2): `warmup.attach`,
`deload`, `technique_throttle.apply`, `time_fit.apply`, `minimum_session.apply`/`estimate_minutes`,
`load_guard`, `volume` and `exposure_ratio` take an optional document that every build-path caller
supplies, and fall back to `load()` only for an adapter caller that has none. Adapter/tooling-only
loads are unchanged and listed in WP3.

### WP5 — Taxonomy (Slice A, 2–3 days, 26 sites plus the rule context)

Build one `Taxonomy` per document build from `CatalogueInputs` (§4.3) and thread its `entities`
mapping to the sites the cold probe reaches. `build_from_inputs` constructs it once and puts it
on the view (`store.taxonomy`); `RuleContext.from_view`/`_from_history` take an optional
`entities` argument, and the converted feature functions (`derived`, `recent_stress`,
`lift_adjustment`, `volume`, `vbt_calibration`) plus the resolver-policy parsers take the same
optional `entities` mapping, falling back to `exercises.taxonomy()` only when none is supplied.
Carrying the mapping rather than the `Taxonomy` object avoids putting compiled patterns into a
fingerprint; the object itself stays on the view for the few reads that need more than entities.
Sites outside the document build (tooling and the generated-docs renderer) keep the singleton
fallback by design; selection is no longer one of them (`DEC-RESOLVER-48`).

The probe's taxonomy read is in `rules/context.py`; that seam crosses one package boundary
(`rules/` stays server-only and stateless), which is why WP5 is a day longer than the original
count suggested.

**Implemented 2026-12-15 on `prescribe-document-reader`.** Measured: `Taxonomy.from_document`
costs ~1.6 ms per build; a cold build of all four session types now makes **zero**
`yaml_files.load_yaml_file` calls; a build with `exercises.taxonomy()` patched to raise passes all
four session types; the structural parity test compares the document taxonomy with the singleton
(entities, aliases, pattern sources). `DocumentView.dated_state` was added along the way because
the resolver path reads it (see the limitation below).

**Limitation found, not fixed:** a *resolver-enabled* document build still fails, for reasons
unrelated to taxonomy. `DocumentView` now serves dated state, but `evaluator.evaluate_assignment`
still calls `build_prescription(conn, ...)` for its final build and has no connection, and the
candidate catalogue is read from disk rather than carried by `ConfigBundle`. The guarantee in
this slice therefore covers the **fixed-template document build**; resolver replay is a
follow-up (§10, Q6).

### WP6 — Guard, schema v7 and replay-direction test (Slice A, 1–2 days)

**Implemented 2026-12-15 on `prescribe-document-reader`.**

- **Cold replay acceptance test.** `test_a_saved_document_replays_in_a_cold_process_without_config`
  renders a gathered document, then runs a fresh interpreter that patches
  `yaml_files.load_yaml_file` and `Path.read_text` (for `config/` paths) to raise, parses the
  document with WP0's reader, builds, and asserts stdout is byte-identical to the in-process
  build with equal frames. `Path.read_text` matters: the injury document bypassed `yaml_files`.
  A cold process cannot hide a read behind a cache.
- **Static guard.** After the `paths` conversion (2026-12-15) the guard is **package-wide**:
  `utils.config_io` is the only config-path resolver, and
  `test_no_prescribe_or_feature_module_imports_the_config_paths` scans `prescribe/` and
  `features/` with the adapters (`gather`, `core_cli`, `config_io`) and §7 tooling explicitly
  allow-listed. The narrower `_BUILD_CORE` ratchet remains as a second check. `store_view.py`
  delegating to `queries` is out of scope: the guard bans `paths`, not the store seam.
- **Replay-direction test.** `test_mutating_an_injected_document_changes_the_prescription`
  mutates the stress document and the session-template document after a WP0 round-trip and
  asserts the prescription changes. Fields the fixed-template build does not consult are covered
  by the cold guard, not by a no-effect allow-list.
- **Schema.** `SCHEMA_VERSION` moved to `prescription-inputs-v7`; v6 documents are rejected by
  `PrescriptionInputs.__post_init__`, covered by `test_the_previous_schema_version_is_rejected`.
  Fingerprints change once at this commit; the programme cache went cold in WP1a.
- **Register and index.** LIM-81 records the scope limits (§2.4, §10 Q6); the README index marks
  Slice A and Slice B implemented.

### WP7 — Resolver document replay (follow-up, implemented 2026-12-15)

Slice A closed only the fixed-template path. WP7 closes the resolver path:

- The evaluator's final build goes through `engine.build_from_view` with the document's
  derived block, so it needs no connection; `owns_pending=False` keeps candidate evaluation
  read-only.
- The resolver policy is parsed **once per build** and attached to `EvaluationInputs`; it was
  previously re-parsed for every finalist (132 session-template reads on the trace fixture).
- Templates, the candidate catalogue (`config.variants`) and the injury-preference document
  travel in the bundle and are passed through policy/catalogue parsing. Schedule, availability
  and volume-budget helpers read the view's documents instead of loading files.
- `DocumentView` serves dated state and training days; `training_days` used the wrong key
  (`date` instead of `occurred_on`), and constraints bypassed its own taxonomy.

Evidence: a cold resolver-enabled document build makes **zero** config reads (test); the policy
parses once per build (test); a read-only replay of a production resolver document is
**byte-identical**; `check.sh`, core, golden and resolver-golden suites pass.

### WP7 follow-up — carried resolver history (2026-12-16, branch `resolver-choice-history`)

WP7 closed the file-read and connection clauses but not the **history** clause. Two reads on the
resolver path still went only through the live connection: the generator's choice history
(`StoreView.choice_history`) and role-quality's performed-slot exposure
(`StoreView.previous_choices`). `gather.derived_inputs` set `choice_history=()` unconditionally
and `DocumentView.previous_choices` raised, so a saved document replayed with no rotation history
and no role-quality snapshot; the "byte-identical" claim above held only for a fixture with no
completed sessions.

The fix carries both reads in `DerivedInputs.derived`: `choice_history` (newest first, merged by
date) and `previous_choices` (performed exercise per template slot position, resolved through the
set's own `substitutes_plan_item_index` / `prescription_item_index` attribution, so a substitution
is the exposure, not the frozen plan). `core.document_for` passes the request's session type;
`gather.derived_inputs` rebuilds the template from the document's own session-template text to
supply the slot ids. `role_quality.snapshot` accepts `suitability` and `previous` so a
connection-free build passes them instead of querying; `evaluator.evaluate_assignment` does so
when it has no connection but its derived block carries them. `SCHEMA_VERSION` moved to
`prescription-inputs-v8` because the derived block gained required semantic history: v7 documents
are rejected rather than read without it. No database migration.

Evidence: `tests/test_prescribe_core.py` — the document view and the gathered derived block equal
`StoreView.choice_history`; a completed session that planned competition squat and performed belt
squat under the plan attribution yields `previous_choices == {1: "belt_squat"}`; the adapter and
document evaluator produce identical role-quality snapshots (specificity 1, versus the neutral 2
with no history); the adapter build and the document build produce identical prescription payloads,
and a document round-trip keeps the attribution. Full and golden suites are unchanged.

**Residual — closed 2026-12-16 (slot-id remap).** The performed-slot map is keyed by position in
the template the document gathered (the configured session template), while the evaluator ranks
the resolver's *shaped* template: minimum-session shaping prunes optional slots, so a configured
position can name a different slot (or none) there. The document now carries the configured
template's slot ids (`DerivedInputs.template_slot_ids`, set by `gather.derived_inputs`), and
`role_quality.snapshot` accepts `previous_slot_ids`: when the evaluator passes the document's
slot ids it remaps the carried map by slot identity, and a shaped slot with no configured
counterpart (an accessory session's synthetic slots) stays neutral. The adapter path
(`previous=None`, live connection) is unchanged. `SCHEMA_VERSION` moved to
`prescription-inputs-v9` because the derived block gained the slot identity; v8 documents are
refused rather than read with an unportable map. No database migration.

Evidence: `tests/test_prescribe_core.py::test_the_shaped_template_remaps_the_carried_performed_slot`
builds the minimum-session shape (which drops the power slot, moving `squat_main` from
configured position 1 to shaped position 0), proves the carried map's configured position is
absent at the shaped position, and asserts that the adapter and document evaluator produce
identical prescription payloads and identical role-quality snapshots, with main-lift specificity
1 (same pattern) instead of the neutral 2 the unremapped map reads. Full-template document
builds remain exact parity, and the previous-schema rejection test now refuses v8.

**Accessory-fallback taxonomy read closed 2026-12-16:** `_accessory_fallback` named the
requested template's primary pattern through `exercises.taxonomy()`, so a resolver document
build that took the no-main-lift fallback could still read `config/` for its omission note.
The fallback now reads `store.taxonomy`, the taxonomy `build_from_inputs` rebuilt from the
document. `test_the_accessory_fallback_replays_in_a_cold_process` drives that fallback in a
fresh interpreter with every config read poisoned and a document-only pattern, and asserts the
omitted-pattern note carries it. The compensation slot needed no behaviour change:
`_apply_compensation` has passed `blocked_volume` to `simulate_compensation` since `ee1cea8`,
and `test_the_engine_withholds_the_compensation_slot_on_a_blocked_pattern` covers the outcome.
`test_the_engine_passes_the_injury_map_into_the_compensation_slot` now pins the wiring itself,
so a later call that drops the map fails even if the selector's gate stays correct.

## 6. Risks and hazards

| Risk | Why it matters | Mitigation |
|---|---|---|
| **A hash moves** | This is a refactor, not a behaviour change | `pytest tests/ -m golden` after every commit; a moved hash is stop-and-report, never re-baseline |
| **`load` and `from_document` drift** | The exact bug that already bit `ResolverPolicy` | `load` delegates; a test asserts the two agree for every shipped document |
| **A test stubs `load` and the build now calls `from_document`** | Silent fall-through to a real file read | Convert the stub when the call site converts; grep for the class name in `tests/` before each phase |
| **`_freeze` on a new `ConfigBundle` field** | `MappingProxyType` is not JSON-serialisable and several values reach prescription notes; cost a full suite to discover once | Any field that reaches a note stays out of the frozen bundle, or is converted at the boundary |
| **Exact-text documents** | `session_types`, `resolver_policy`, `rule_document` stamp a SHA-256 of their bytes | Never re-serialise them; carry text, as today |
| **Injection changes a default** | A `None` that previously meant "load the file" now means "no config" | The default stays "load the file"; only an explicit document skips it |
| **Taxonomy rebuilt per build** | One construction is the design; 26 would re-parse a large catalogue repeatedly inside one build | Build once in `build_from_inputs`; WP5 measures it and only memoises in the adapter if material |
| **A warm cache makes the guard pass falsely** | `taxonomy()` and the path/digest caches hide a file read in a reused process | §8 layer 3 runs in a fresh subprocess; mutation-check it before accepting it |
| **The inventory is bigger than measured** | The first count named two `engine.py` sites; a cold probe found four documents over six paths, including one outside `prescribe/` | Run the probe (§3.2) at every WP boundary; its output, not this list, is the scope authority |

## 7. Out of scope

- `resolver_admin.py`, `evaluator_ab.py`, `dwell_ab.py`, `shadow.py` — tooling, not the production
  build path. 6 of the 102 matching lines (5 configuration sites).
- `utils.exercises.taxonomy()` outside `prescribe/`, including the web UI.
- `measurements`, `symptom_vocabulary`, `observations`, `monitoring`, `injury_preference`,
  `heavy_spinal`, `derived_structure`, `shadow_report` — no in-`prescribe/` load site.
- The `apply_selection` exception carried over from the predecessor plan — out of scope at the
  time; **closed 2026-12-18** (`DEC-RESOLVER-48`).
- A published JSON schema, a cross-version compatibility guarantee or document migration — WP0
  defines one internal, versioned format and rejects unknown versions.
- Replacing pandas with plain records inside the engine. The frames keep their dtypes and WP0's
  reader restores them; a de-pandas rewrite is a separate project, not this plan.
- Any change to prescription behaviour, loads, sets, thresholds or rule semantics.

## 8. Test strategy

Four layers, each catching what the one before it cannot.

1. **Golden hashes** — 27 prescription + 18 resolver cases, byte-identical after every commit.
   Catches behaviour drift.
2. **Path agreement** — for every document, `from_document(raw) == load()` on the shipped
   config. Catches a second parser drifting from the first. This is the `ResolverPolicy` lesson
   turned into a test.
3. **Cold round-trip guard** — gather a document, render it, then parse and build it in a **fresh
   subprocess** with the config directory unavailable; assert identical output and equal frame
   dtypes. Catches an unconverted read that
   the static guard cannot see, including the `engine.py` pair and the taxonomy singleton. In a
   warm process the caches would hide the read, so this layer is only meaningful cold; it can go
   green only after WP5 and is WP6's acceptance test.
4. **Replay direction** — parse a document through WP0's reader, mutate each injected document
   with the real `config/` unavailable and assert the output changes, or record a dated no-effect
   entry. Layer 3 proves independence from
   disk; this proves each document is actually consulted, which the goldens cannot distinguish
   when the on-disk bytes equal the bundled bytes.

The static import guard is added last, as a cheap backstop, not as the acceptance test. WP2 adds
a narrower ratchet earlier: the converted sites must fail if `MinimumSessionConfig.load`,
`Schemes.load` or `StressConfig.load` is called. WP5 adds the taxonomy ratchet: a document build
fails if `exercises.taxonomy()` is called. WP6 implements layers 3 and 4: the cold replay test
poisons `yaml_files` and `Path.read_text`, and the replay-direction test mutates two injected
documents and requires the prescription to move. A targeted static ratchet keeps a direct
`utils.paths` import out of the build-core modules; the adapters that must read files stay
exempt.

**Slice B adds a fifth layer — the full-document loader ratchet.**
`test_a_full_document_build_calls_no_config_file_loader` keeps every `ConfigBundle` field
populated (the opposite of the partial-document test), poisons `config_io`, `yaml_files`,
`exercises.taxonomy` and **every** configuration `load` in the package, and then builds the
option matrix — plain, minimum session, technique throttle, structured top set (preferred and
required) and projected items — for all four session types. A reachable fallback fails as an
`AssertionError` naming the class, so an unconverted site is reported rather than read. It found
the top-set policy read (§5, WP4), which no earlier layer reached because the default request
leaves the structured top set off.

## 9. Verification

Narrowest first, after every commit:

```
.venv/bin/python -m ruff check strength_coach tests
.venv/bin/python -m pytest tests/test_prescribe.py tests/test_feature_documents.py tests/test_prescription_inputs.py -q
.venv/bin/python -m pytest tests/ -m golden -q          # 27 passed, hashes unchanged
.venv/bin/python -m pytest tests/test_resolver_golden.py -q   # 18 cases, unchanged
.venv/bin/python -m pytest tests/ -p no:randomly
```

Baseline on `9615cccf`: full suite **2889 passed**, `ruff` clean.

**Slice B evidence on the merged tree (2026-12-16):** `ruff check strength_coach tests` clean;
`tests/test_prescribe_core.py` + `test_docs_manifest.py` + `test_docs_consistency.py` pass;
`tests/ -m golden` **27 passed** with hashes unchanged; `tests/test_resolver_golden.py`
**18 passed**; full suite **2936 passed, exit 0** (2971 collected, 35 deselected by the default
marker lane). The full run used a `TMPDIR` on the data disk because the machine's 1.9 GB `/tmp`
tmpfs was full from earlier pytest temp trees; that is an environment fact, not a test result.

## 10. Open questions

1. **Does the guard cover the build path or the package?** The package, since the `paths`
   conversion (2026-12-15). `utils.config_io` is the only config-path resolver; the guard scans
   `prescribe/` and `features/` and allow-lists the adapters (`gather`, `core_cli`, `config_io`)
   plus §7 tooling. `store_view.py` still delegates to `queries` by design: the guard bans
   `paths`, not the store seam.
2. **Is a new `ConfigBundle` field the right home for `selection`, `stress` and `injuries`?**
   Yes — they are configuration the build reads, which is what the bundle is for. The alternative,
   a second bundle, splits the hash surface for no benefit. `demands` is the exception: it already
   lives in `CatalogueInputs` and stays there. All four of those fields (`selection`, `stress`,
   `injuries`, `injury_preference`) landed by the end of Slice B; `selection` is optional so a
   document saved before it still parses.
3. **Does `SCHEMA_VERSION` move?** It moved once, to `prescription-inputs-v7`, at WP6
   (2026-12-15), when the fixed-template document build stopped reading `config/`. The fingerprint
   changed at that commit; the programme cache had already gone cold in WP1a, when the bundle
   gained `stress`, and it went cold again in Slice B when it gained `selection`. `SCHEMA_VERSION`
   did **not** move again: the new field is optional and an older v7 document still parses.
   **Amended 2026-12-16:** it did move again, to `prescription-inputs-v8`, for the carried
   resolver history (WP7 follow-up). That block gained required semantic history, so v7 documents
   are rejected rather than replayed without it; the statement above describes the Slice B state.
   **Amended again 2026-12-16:** it moved to `prescription-inputs-v9` for the configured
   template's slot identity (`DerivedInputs.template_slot_ids`), so a v8 document is rejected
   rather than read with a performed-slot map that cannot be remapped onto a shaped template
   (`LIM-82`).
4. **What happens to a document gathered before this change?** A v6 document is **rejected** by
   WP0's reader and the explicit error in `PrescriptionInputs.__post_init__` — accepted, it would
   silently reintroduce the ambient read the clause forbids. No migration is needed and no v6
   file is known to exist: the reader and the version bump shipped together on this branch.
5. **Is the saved document a public contract?** No. It is an internal, versioned format for replay
   and diagnostics: unknown versions are rejected, nothing is migrated, and no schema is published.
   The predecessor's internal-seam decision stands (its §10, Q1).
6. **Does a resolver-enabled document build replay?** Yes, since WP7 (2026-12-15). The evaluator
   builds through `engine.build_from_view`; the resolver policy is parsed once per build; templates,
   the candidate catalogue (`config.variants`) and injury-preference travel in the document. The
   cold resolver replay test poisons every config read, and a read-only replay of a production
   document reproduced its prescription byte for byte. **Amended 2026-12-16:** the replay also
   carries the generator's choice history and the performed-slot exposure, so the resolver's
   rotation and role-quality ranking survive; see the WP7 follow-up and `LIM-81`.

## 11. Approval

This changes the input shape of the most safety-critical module in the repository and touches the
golden-hash path. Per the workspace `AGENTS.md` it requires a plan and owner approval before
implementation. This document is that plan.

**Approved and implemented.** Slice A and WP7 were approved and merged on 2026-12-15. Slice B was
approved by the owner, implemented on 2026-12-15 and merged on 2026-12-16. The split into Slice A
and Slice B happened on 2026-12-14.

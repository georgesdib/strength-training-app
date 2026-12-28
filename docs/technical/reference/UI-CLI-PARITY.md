# UI ↔ CLI PARITY

**Status:** current audit, 2026-10-23.
**Standard:** a capability has first-class parity when the UI calls the same core function as the
CLI. The in-browser Terminal was removed on 2026-10-28 (`DEC-WEB-02`), so the fallback for an
uncovered action is now the CLI itself; that is not parity either.

---

## 1. Fixed gap: UI prescriptions are now persisted

Before this change, `/api/prescribe` returned a plan but wrote no `prescription` row. The UI
could start a workout from that plan, but the artifact only existed in the workout snapshot.

Now, when the athlete **starts a workout from a UI prescription**:

1. the plan is written as a `prescription` row and its `prescription_item` rows;
2. `MOD-*` provenance is written to `prescription_modifier`;
3. the workout is inserted with that `prescription_id`;
4. all of this happens in one transaction;
5. a failed start (including an active workout) rolls everything back.

`/api/prescribe` remains a **read-only preview**. Repeated previews do not create duplicate
prescriptions. The artifact is created on commitment, not on preview.

This is deliberate: the UI is a planning surface until the athlete starts the workout.

## 2. First-class parity

| Area | CLI | UI | Notes |
|---|---|---|---|
| Import CSVs | `import` | Import page | same importer |
| Database save/restore | `tools/db_transfer.py export/import` (including `--strict-code-schema`) | Settings → Database **Save DB** / **Restore DB**; `/api/database/*` | same utility for export and strict import; the UI omits local config and upgrade/fill and restarts the web service for the replacement; the CLI keeps those explicit opt-ins |
| Illness episode | no CLI command | Today panel | the retired `readiness illness` command was replaced by the Today panel; the episode service is shared |
| Workout start/perform | CLI subset | Workout page | UI-first start; both write the same workout |
| Workout sets/update/remove/end/abandon/import | `workout ...` | Workout page | same workout functions |
| Review one session | retired with the rubric (`DEC-EVAL-09`) | Review page shows stored scores read-only | n/a |
| Post-lift form rating | no CLI command | Workout + History edit | UI-only capture; same rubric item from stored ratings |
| Minimum effective session | `run --minimum-session` | Prescribe controls | same volume-only core; `MOD-MIN-001` |
| Technique throttle | `run --technique-throttle [--throttle-pattern ...]` | Prescribe controls | same load/RIR core; repeatable pattern scope; `MOD-TECH-001` |
| Programme forecast | `programme` | Programme page | same forecast |
| Outcomes | `outcomes` | Outcomes page | same report |
| Measurements | `measure` | Measures page | same metric service |
| Exercise catalogue | `exercise list/set/add/edit` | Exercises sub-pages, including tax/session-role/collection/load-basis/inference fields and the Selection catalogue sub-page for collection member order and comparability pairs | same `exercise_add` service for catalogue writes; `exercise set` edits taxonomy only; `exercise edit` edits an existing exercise and its catalogue memberships; collection definitions/selectors and exception editing remain manual YAML/code; slot-to-collection references are template YAML in both |
| Athlete profile/constraints/suitability | `state` | Athlete → Profile / Constraints sub-pages | individual edits only; see gaps |
| e1RM set/list/withdraw | `e1rm set/list/withdraw` | Athlete page ledger and override form, Exercises → Exercise catalogue, post-workout panel | same overrides; withdrawal is the dated append-only tombstone, never a delete |
| Symptom logging | `symptom` | Athlete → Symptoms & injury sub-page | same region, character and side validation; the form hides characters under *More details*, the CLI repeats `--char` |
| Injury region policy and mappings | `injury [--region] [--show]` | Athlete → Overview (signal, policies) | same config; the CLI prints mapped-lift counts and ids, the UI shows the signal per region |
| Deload state | `deload status` | Today card, Programme banner, prescription warnings | same decision objects: scheduled suggestion, full reactive, per-region local, with the narrowed attribution scope named where it applies |
| Recovery guard status | `exposure status` | Athlete page | same derived guard |
| RIR distribution | `rir --window-days` | Athlete page table | same report |
| Exercise selection | `select` | Workflow preview **Apply selection** (fixed-template only; disabled under resolver mode) | same selection engine; dry-run ranking is CLI-only |
| Retrospective validation | `validate` | Prescribe panel | same report |
| Fatigue model | `fatigue` | Prescribe panel | same shadow report |

## 3. Documented non-parity

These are known and intentional or still open.

| Gap | Current state | Decision |
|---|---|---|
| UI prescribe preview artifact | `/api/prescribe` is read-only until workout start | intentional; start commits the artifact |
| CLI `run --llm` prescription narrative | web Narrate covers capability envelopes, not the prescription run | documented CLI-only; read-only, no plan change, no proposal surface |
| `review --pending` bulk queue | retired with the rubric (`DEC-EVAL-09`); the Review page is read-only | closed |
| `state --import` YAML | UI has individual state forms only | accepted design choice 2026-11-13 (`LIM-27`); CLI only since `DEC-WEB-02` |
| `symptom --show` raw history | UI shows injury signal/current tables | partial |
| `volume --weeks/--date` | UI panel uses the default 4-week window | partial |
| Volume budget | `volume --budget`; `state --volume-budget/--main-lift-policy`; `run --drop-confirm` | Prescribe **Weekly volume** panel; Athlete profile fields; compensation preview/application; Settings **Volume budget**; `GET/POST /api/settings/volume` | full |
| Settings profile (step 5) | `settings profile show/set/unset/reset --guard-confirm --reason` | Settings **Settings profile** editor; `GET/POST /api/settings/profile` | full |
| Resolver policy/preview (step 5) | `resolver validate`; `resolver policy show/save/restore`; `resolver preview`; `settings profile ... --resolver-enable-confirm` | Settings **Resolver** panel; `GET/POST /api/resolver/policy`, preview and suitability endpoints; profile POST accepts `resolver_enable_confirmed`; both read the same generated-session snapshot/provenance | full |
| Modalities (5b/5c) | `settings modalities list/show/set` with guard flags | Settings **Modules**; `GET/POST /api/modalities`; profile factor editor | full |
| `exposure ratio` | Prescribe **Exposure ratio** panel (same `compute`) | full |
| `select --fatigue` | CLI only; the web selection preview panel was removed | intentional |
| `exercise demands set/clear` | Exercises details `Demand profile` rating form | full |
| `residual` | Prescribe **Performance residual** panel (same `compute`) | full |
| `shadow` | Prescribe **Shadow review** panel (same `report`) | full |
| `continuity --date` | UI panel uses the default date | partial |
| `fatigue --date` | UI panel uses the default date | partial |
| `validate --max-dates` | UI button uses 12 dates | partial |
| `block --force` reset | profile/block form exists; explicit reset path is not first-class | partial |
| `web` command | the UI is the web server | CLI-only by definition |
| iOS pairing/devices/revocation | `ios pair`, `ios devices`, `ios revoke` | none | CLI-only by design: the phone never issues or revokes its own credential (IOS-PHASE-1-CONTRACT §6) |

## 4. UI-only capabilities

- Outcomes page (strength + longevity + data coverage).

- Illness start/end UI on the Readiness page.
- Active-workout per-exercise history (read-only; no CLI command).

These are UI surfaces over core functions; they do not violate parity.

## 5. Rules for future features

1. Implement the decision in Python once.
2. Expose it in the CLI and UI where practicable.
3. The UI must call the same function, never reimplement the arithmetic.
4. If a capability is reasonably UI-inappropriate (bulk YAML import, host operation), record
   the exception here and in `docs/technical/features/WEB-UI.md`.
5. A failed UI write must not leave a partial prescription, workout or provenance row.

## 6. Relevance to D

Minimum-effective-session mode must:

- use one shared decision function;
- persist `MOD-MIN-001` through the same `prescription_modifier` path;
- appear in the frozen workout plan;
- be exposed in both the UI and CLI;
- be measurable through planned-versus-actual sets in session feedback.

The UI prescription-persistence gap is now fixed for the commitment path. The remaining gaps
above do not block D.

## Related

- **UI surface:** [UI-MAP.md](UI-MAP.md)
- **Evidence:** [WEB-UI.md](../features/WEB-UI.md)
- **Decisions:** [DECISIONS.md](../decisions/DECISIONS.md)
- **Open questions:** [OPEN-QUESTIONS.md](OPEN-QUESTIONS.md)
- **Roadmap:** [ROADMAP.md](../../../ROADMAP.md)

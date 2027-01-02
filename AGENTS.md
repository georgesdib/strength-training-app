# AGENTS.md — strength-training-app

Lean entry point for agents editing the Python server. Read the workspace-level
../AGENTS.md first, then the topic document for the task:

- docs/agent/AGENT-WORKFLOWS.md — orientation, code layout, tests, documentation, CLI/UI parity.
- docs/agent/AGENT-MIGRATIONS.md — append-only and schema/migration rules.
- docs/agent/AGENT-DEBUGGING.md — logs, failure triage, data quarantine and long-running tests.

ROADMAP.md holds open and future work only; completed roadmap history is in `docs/archive/ROADMAP-DONE.md` and retired/decided-against work is in `docs/archive/ROADMAP-RETIRED.md`, both read only for an audit or a past-deliverable question. docs/technical/decisions/DECISIONS-CURRENT.md holds the current invariant decisions, and docs/technical/decisions/DECISIONS.md is the append-only full record. Do not duplicate any of them here.

Output discipline and high-risk approval rules are defined by the workspace `../AGENTS.md`.

## Authority

The server is authoritative for prescriptions, loads, sets, progression and scoring. The LLM may explain or propose, never compute or veto the rules. The iOS client
must not define training policy.

## Wording

"The web UI" and "the UI" mean this server's browser UI under `strength_coach/web/static/`
(served by `run-web.sh`), never the GUI of an agent harness the session runs in.

## Decisions

Record a `DEC-*` row only for an invariant or contract: a choice that is expensive to reverse
or that an agent might silently undo. Do not record configuration — values or defaults
(including which exercise variant is the default or the candidate order), thresholds,
landmarks, totals, set/rep/RIR/rest numbers, tax ordinals, file inventories, implementation
steps or feature status. Those live in the owning config, tests, feature docs and `ROADMAP.md`;
a configuration change does not need a new decision while the invariant stands. Keep rows
short. The bar and the do-not-record list are in `docs/technical/decisions/DECISIONS.md`; a
decision row is not a specification.

## Typing

Every new or changed piece of code should strive to be type-safe: annotate public
functions and data structures, prefer precise types over `Any` or unchecked casts, and
narrow optional values explicitly. A type-suppression comment is a last resort and must
explain why it is needed. Pyright `standard` is a blocking CI gate for the whole
`strength_coach` package (`./check.sh typing`; completed gate history is in
`docs/archive/ROADMAP-DONE.md` §4.19). The tag-triggered release workflow also runs the same
audit with library source types (`./check.sh typing --deep`). `reportUnknown*` remains
deliberately off: a full-package trial found about 16,000 findings, mostly flowing through
dynamic JSON, SQLite and pandas boundaries, so treating them as blocking needs a separate
annotation project rather than another gate step.

## Branch

- Development happens on development, not main.
- Do not merge or push an integration branch without the owner's explicit instruction.
- Keep CI workflow files aligned with main; branch protection decides what runs.

## Guardrails — do not undo

- The constitution (`docs/technical/reference/RULES-FORMAT.md`, `config/rules/`) is the source of truth.
- Never let the LLM do arithmetic, invent thresholds, or override policy.
- 0 is column-specific. Never apply a global sentinel rule.
- Prescriptions, critiques, calibrations and rule versions are append-only.
- Never deduplicate repeated training sets.
- Resolve unknown exercise names; never silently drop them.
- User goals, injuries and preferences are stored state, not prompt text.
- Empty/incomplete input yields unknown, never pass.
- Never commit or transmit `data/`, `private/`, real exports, health data, tokens or keys.
  Local read-only inspection of `data/` is allowed when the owner requests diagnosis; never
  modify the live database or copy health data off the machine.
- The web UI is home-network only; never expose it publicly.
- Ask before changing a hard rule, threshold, data interpretation or migration.

## Definition of done — short form

1. Narrowest relevant tests pass — `./check.sh` (fast lane; see `docs/agent/AGENT-WORKFLOWS.md` §4).
   A full run (`./check.sh full`) is not required before pushing.
2. ruff check passes for the changed area.
3. New config has a domain-reason comment; judgement calls become assumptions.
4. Documentation is updated where behaviour changed; docs-consistency checks pass if docs changed.
5. Multi-statement writes use a transaction and leave no partial state.
6. Report only task, files, decisions, test status, risks and next action.

Detailed test recipes and documentation governance are in `docs/agent/AGENT-WORKFLOWS.md`.
The docs index is `docs/README.md` and `docs/manifest.yaml`. A new public document lives in the
directory matching its manifest category — `docs/guides/`, `docs/technical/<area>/`,
`docs/operations/`, `docs/plans/`, `docs/agent/`, or `docs/archive/` for history — and
`tests/test_docs_manifest.py` fails when a classified document sits somewhere else. Migration
specifics are in `docs/agent/AGENT-MIGRATIONS.md`. Client-owned docs (plan, iPhone guide, device acceptance) live in the sibling StrengthApp repository; shared iOS server/client contracts are canonical in the portfolio `docs/contracts/`, and the `docs/design/IOS-*-CONTRACT.md` files here are compatibility pointers only.


### 9.2 Shared documentation ownership

The portfolio repository is canonical for shared project-wide plans, specifications, architecture, server/client contracts, cross-repository decisions and shared acceptance/operations policy. Start at https://github.com/georgesdib/strength-app/blob/main/docs/README.md and locate shared plans under `docs/plans/` and contracts under `docs/contracts/`. Do not copy those documents into this repository; old paths may contain concise compatibility pointers only.

This repository retains Python architecture, API/data-model implementation, schema/migration detail, backend-only tests, server operations and code-coupled docs. `ROADMAP.md` remains the canonical backend implementation-status source; do not create a competing portfolio status table. When backend implementation changes invalidate a shared requirement, update the portfolio canonical plan/contract and this repository's implementation docs/references in coordinated branches.

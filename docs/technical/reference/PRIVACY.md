# PRIVACY AND PUBLIC DOCS

This repository is public. The app is local-first and uses a single local data store. The web
UI is exposed on the owner's home LAN with no authentication and no TLS; this is an explicitly
accepted, permanent risk (`LIM-57`, `DEC-WEB-04`) and must not be exposed to the public internet.

## 1. Rule

Public docs must not contain:

- exact personal health history or symptom episodes;
- exact personal performance values or body measurements;
- exact single-athlete sample sizes or dates that identify a training history;
- raw exports, database rows or workout logs;
- real usernames, passwords, gender values or other account/profile values.
  Design and roadmap examples must use placeholders; credentials and profile values belong only in
  the private setup record or the local CLI, never in the public repository.

Use a general description, a synthetic example, or move the exact detail to `private/`.

## 2. Where private material lives

- `data/` — local database and raw exports (git-ignored).
- `private/docs/` — personal evidence, baselines, context and audit appendices (git-ignored).
- `private/docs/PRIVATE-CONTEXT.md` — the exact details intentionally omitted from public docs.

## 3. What is still public

- design decisions and their rationale without personal values;
- rule IDs, config assumptions and code paths;
- aggregate method descriptions;
- synthetic test fixtures;
- evidence citations.

## 4. Commits

Do not add personal data to public docs or commits. Keep current public documentation free of
the exact personal details listed above.

## 5. Adding docs

Before committing a doc, ask:

1. Is this a personal value, date, symptom or sample size? → private.
2. Is this a reproducible method or rule? → public.
3. Is this an example? → synthesise it.
4. Does a test need it? → synthesise it; never read `data/raw` in a public test.
5. Is it classified? → add public docs to `docs/manifest.yaml` with audience `public`; never add
   a `private/` path to the public manifest.

## 6. Scope

This policy does not make the repository anonymous. It keeps new public documentation free of
personal health and performance detail. The app data stays on the owner's server except when
the owner explicitly configures an external LLM provider: the selected feature then sends its
constructed prompt/payload to that provider. The web UI is temporarily reachable on the home
LAN over unauthenticated HTTP (`LIM-57`). Do not expose the server to the public internet or put
it on an untrusted network. One owner-approved exception: an authenticated gateway outside this
repository passes the read-only Intelligence MCP results to the owner's own Claude account, so
those results then reach that provider.

## 7. External LLM provider

`provider = "null"` is the default; an unconfigured checkout sends nothing. When an external
provider is configured, the current narrative, chat and local-knowledge explain paths send only
the facts they construct; the deterministic core and the local database remain local. API keys, unrelated
history and free-text notes are not sent by default.

Structured injury, symptom, health and suitability data can also be sensitive. The actual
outbound payloads of the current narrative, chat and explain paths, and every new LLM
capability, must be covered by the field-level outbound-data inventory required by
[`LLM-INTEGRATION-PLAN.md`](../../plans/LLM-INTEGRATION-PLAN.md) §8.1: what is transmitted, what stays
local, the sensitivity class and the exclude/minimise/transform/informed-opt-in decision for
each field. No new capability may be enabled until its inventory is complete; the current
calls must be included in that review. Payload-minimisation and redaction tests, a user-facing
disclosure before enabling, and a fresh privacy/security review before remote or multi-user
deployment are required. This is a documentation requirement for the work, not a claim that
all of it is implemented today.

### Plan-suggestion capability (2026-12-24)

The web plan-suggestion chat transmits only the selected live plan's date/session type, item
fields (exercise ids, sets/reps/load/RIR/rest/essential/set groups/warm-up/provenance),
current-plan warnings and session-time estimate, active constraint rules (kind/region/severity/
forbidden patterns or exercises), suitability flags for rated exercises, and the allowed
taxonomy ids/display/pattern vocabulary, plus the user's chat messages. It never sends API keys,
device/pairing ids, free-text notes, unrelated history, or unredacted private data. Injury and
suitability facts are sent only after an explicit consent checkbox; the UI discloses the
configured provider before enabling. The model returns proposal operations only; no load values
are accepted from it, and Python validates and resolves every proposal before any replacement
plan can be accepted. Trace records retain model/token/status metadata, not the prompt or reply.

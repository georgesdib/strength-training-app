"""Server chat: multi-turn over a fresh read-only capability dossier.

The first slice does not use model tool calling (the configured provider stalled on it). Each turn
supplies a compact dossier and the model answers from it; no number is computed and no artifact is
written.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Protocol

from strength_coach.intelligence.auth import INTERNAL_PRINCIPAL
from strength_coach.intelligence.estimates import normalize as normalize_estimates
from strength_coach.intelligence.estimates import values as estimate_values
from strength_coach.intelligence.model.narrative import narrative_facts, number_warnings
from strength_coach.intelligence.model.prompt_facts import prompt_facts
from strength_coach.intelligence.service import IntelligenceService


class ChatClient(Protocol):
    """The one model call this module needs. Injected by the caller so the intelligence package
    does not import the agents/model layer (ADR-INT-002's boundary)."""

    def complete(self, prompt: str, **kwargs: Any) -> Any: ...


_BASE_PROMPT = (
    "You are a training assistant. Answer only from the supplied training facts. Never prescribe "
    "a load or plan or give medical advice. Every digit in answer must appear in the facts or in "
    "estimates; field is one of e1rm_kg, readiness.score or load_kg when it applies, otherwise "
    "omit field and use a label. Any number you compute that is not in the facts belongs in "
    "estimates. Keep answer under 200 words. Suggestions are proposals and are never applied."
)

SYSTEM_PROMPT = _BASE_PROMPT + (
    " Return JSON only with keys answer (string), suggestions (array of 0-6 strings) and "
    "estimates (array of 0-6 objects with field, label, value, unit and optional basis)."
)

#: Chat may answer *or* ask for one capability. The alternative is stated in the system prompt
#: because the model follows it there: with only the user prompt offering a fetch, the live model
#: answered "the facts do not cover it" every time and never requested one.
CHAT_SYSTEM_PROMPT = _BASE_PROMPT + (
    " Return JSON with keys answer (string), suggestions (array of 0-6 strings) and estimates "
    "(array of 0-6 objects with field, label, value, unit and optional basis). If the supplied "
    "facts do not answer the question, instead return exactly one key, fetch, whose value is "
    '{"capability": NAME, "payload": {...}} using only the capabilities listed in the request: '
    "requesting is the right answer when an allowed capability would cover the question. A fact "
    "block carrying a compacted marker was cut for size, so its facts are incomplete: request "
    "that capability rather than reporting what the marker says was dropped. Saying the facts do "
    "not cover the question is the fallback when no allowed capability would."
)

@dataclass
class ChatResult:
    """Assistant reply and trace metadata for one intelligence chat request."""

    answer: str
    tokens: int | None
    tools: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    suggestions: list[str] = field(default_factory=list)
    #: The model request and provider response for the UI raw-data disclosure.
    raw: dict[str, Any] = field(default_factory=dict)
    #: Labelled model estimates; never read by a rule or applied.
    estimates: list[dict[str, Any]] = field(default_factory=list)


#: Dossiers are rebuilt whenever the data moves, so the cache only ever saves the repeat work of
#: consecutive chat turns on the same snapshot. Four entries hold every snapshot a conversation can
#: reach in practice; each is ~15k characters of facts.
_DOSSIER_CACHE: OrderedDict[tuple[Any, ...], tuple[list[dict[str, Any]], list[Any], list[str], tuple[str, ...]]] = (
    OrderedDict()
)
_DOSSIER_CACHE_LOCK = threading.Lock()
_DOSSIER_CACHE_MAX = 4


def _dossier_key(service: IntelligenceService, today: dt.date) -> tuple[Any, ...] | None:
    """Snapshot identity for the dossier, or None when the connection cannot be keyed.

    The stamp is the one the schedule cache already relies on: database identity, the revision that
    a write from any other connection bumps, and this connection's own write count. A rebuild per
    snapshot keeps the "fresh facts" rule intact — the dossier still reflects the data at the
    moment of the turn.
    """
    conn = service.connection
    try:
        from strength_coach.prescribe.schedule import _database_key, _schedule_stamp

        database = _database_key(conn)
        if not database:
            # An in-memory database has no stable identity across connections, and the id() of a
            # closed connection can be reused, so it is never cached.
            return None
        data_version, changes, config_stamp = _schedule_stamp(conn)
    except Exception:
        return None
    return (database, data_version, changes, config_stamp, today.isoformat())


#: Capabilities a chat turn may ask for, with the one line the model is shown. Deliberately narrow
#: for the first slice: each entry closes a gap the 2,400-character blocks cannot. Four capabilities
#: already in the dossier are absent on purpose — refetching them would duplicate facts and cost.
#: An empty mapping is the kill switch: the prompt stops offering fetches and the turn is single-call.
FETCH_CAPABILITIES: dict[str, str] = {
    "get_weekly_review": (
        "the full weekly review sections — activity, adherence, sessions, volume, readiness, "
        "progression, programme — for one Monday-Sunday week; payload may set week_end "
        "(YYYY-MM-DD, defaults to the current week)"
    ),
    "get_session_details": (
        "one session's sets, loads, RPE and notes; payload needs workout_id or session_id "
        "taken from RECENT SESSIONS"
    ),
    "get_prescription": (
        "one day's prescription items, modifiers and rule references; payload may set for_date "
        "(YYYY-MM-DD, defaults to today)"
    ),
    "get_readiness_history": (
        "readiness scores for a window; payload takes from and to (YYYY-MM-DD) and "
        "fields: [\"score\"]"
    ),
    "get_adherence_analysis": (
        "prescription adherence over a window; payload may set weeks (1-52) or from and to"
    ),
}

#: Rows of the session index handed to the model so a drill-down can name a real id. It never
#: enters the answer facts; it exists only so the request can be constructed.
SESSION_INDEX_LIMIT = 12

#: Fetches per turn. Two covers a chain the model cannot avoid — find the session, then read the
#: prescription it was measured against — while keeping the worst case at three model calls.
MAX_FETCHES = 2

#: A fetched capability is what the athlete asked about, so it gets a larger block than the
#: prefetched dossier: at the dossier budget its detail was compacted away and the model reported
#: counts instead of the items it had just fetched.
FETCH_BLOCK_CHARS = 8_000

def _fit_blocks(blocks: list[dict[str, Any]], *, limit: int = 18_000) -> list[dict[str, Any]]:
    """Apply the dossier cap to a copy, dropping the lowest-priority blocks and saying so."""
    fitted = list(blocks)
    truncated = False
    while len(json.dumps(fitted, ensure_ascii=False, default=str)) > limit and len(fitted) > 1:
        fitted.pop()
        truncated = True
    if truncated:
        fitted.append({"note": "dossier truncated; ask about a narrower window for more detail"})
    return fitted


def _session_index(service: IntelligenceService) -> list[dict[str, Any]]:
    """Recent sessions the model may reference by id when it asks for a drill-down."""
    try:
        rows = service.connection.execute(
            "SELECT session_id, workout_id, occurred_on, session_type, duration_min, workout_label "
            "FROM session WHERE voided = 0 "
            "ORDER BY occurred_on DESC, created_at DESC LIMIT ?",
            (SESSION_INDEX_LIMIT,),
        ).fetchall()
    except Exception:
        return []
    # Only what a request needs: ids, the date and type to recognise the session, and a short
    # label. The full workout id is dropped when it repeats the session id, and the duration is
    # rounded, because every character here is paid on every turn.
    index: list[dict[str, Any]] = []
    for row in rows:
        item: dict[str, Any] = {
            "session_id": row["session_id"],
            "occurred_on": row["occurred_on"],
        }
        if row["workout_id"] and row["workout_id"] != row["session_id"]:
            item["workout_id"] = row["workout_id"]
        if row["session_type"]:
            item["session_type"] = row["session_type"]
        if row["duration_min"] is not None:
            item["duration_min"] = round(float(row["duration_min"]), 1)
        if row["workout_label"]:
            item["workout_label"] = str(row["workout_label"])[:60]
        index.append(item)
    return index


def _answer_prompt(
    history: str,
    blocks: list[dict[str, Any]],
    sessions: list[dict[str, Any]],
    *,
    allow_fetch: bool = True,
) -> str:
    """The answer prompt, with the optional one-fetch instruction the model may answer with."""
    if allow_fetch:
        opening = (
            "Answer the latest athlete message using only these facts. If a block carries a "
            "compacted marker, its rows were cut for size and the capability can be fetched in "
            "full: request it instead of explaining what is missing. If the facts do not cover "
            "the question at all, request one of the allowed capabilities below; say it is not "
            "covered only when none of them would."
        )
    else:
        # The one fetch is spent. Offering it again made the live model request a second
        # capability and answer with the request text instead of an answer at all.
        opening = (
            "Answer the latest athlete message using only these facts. Do not request another "
            "capability: one has already been fetched for this turn, and the answer must come "
            "from the facts above."
        )
    instructions = [opening]
    if allow_fetch and FETCH_CAPABILITIES:
        offered = "\n".join(f"- {name}: {line}" for name, line in FETCH_CAPABILITIES.items())
        instructions.append(
            "\nIf — and only if — the facts above do not cover the question, you may request one "
            'capability instead of answering: reply with exactly {"fetch": {"capability": NAME, '
            '"payload": {...}}} and nothing else. Allowed capabilities:\n' + offered
        )
        if sessions:
            instructions.append(
                "\nRECENT SESSIONS (use these ids; never invent one):\n"
                + json.dumps(sessions, ensure_ascii=False, default=str)
            )
    facts = json.dumps(blocks, ensure_ascii=False, default=str)
    return "\n".join(instructions) + "\n\nCONVERSATION:\n" + history + "\n\nFACTS:\n" + facts


def _parse_fetch(text: str) -> tuple[str, dict[str, Any]] | None:
    """A validated fetch request, or None when the model answered instead.

    Anything that does not name an offered capability with an object payload is refused here; the
    turn then falls back to the dossier answer rather than executing an invented request.
    """
    data = _json_object(text)
    if data is None:
        return None
    request = data.get("fetch")
    if not isinstance(request, dict):
        return None
    name = request.get("capability")
    payload = request.get("payload", {})
    if not isinstance(name, str) or name not in FETCH_CAPABILITIES:
        return None
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        return None
    return name, payload


def _build_dossier(
    service: IntelligenceService, today: dt.date, start: str
) -> tuple[list[dict[str, Any]], list[Any], list[str], tuple[str, ...]]:
    """Execute the seven dossier capabilities and project each into its prompt block."""
    cases = [
        ("get_weekly_review", {}),
        ("get_training_overview", {}),
        ("get_prescription", {}),
        ("get_readiness_history", {"from": start, "to": today.isoformat(), "fields": ["score"]}),
        ("get_adherence_analysis", {"weeks": 12}),
        ("get_programme_block_summary", {}),
        ("get_longevity_assessment", {}),
    ]
    blocks = []
    envelopes = []
    tools = []
    for name, payload in cases:
        result = service.execute(INTERNAL_PRINCIPAL, name, payload)
        if not result.ok:
            continue
        envelope = result.envelope
        envelopes.append(envelope)
        tools.append(name)
        # One compacted block per capability: the dossier cap is 18k characters and the raw
        # envelopes total ~90k, so the full facts never fit. prompt_facts cuts row-level detail
        # and names what it cut; the envelopes themselves are untouched.
        blocks.append(prompt_facts(envelope))
    from strength_coach.features import programme as programme_feature

    blocks.append(
        {
            "capability": "programme_header",
            "status": "ok",
            "data": programme_feature.header(service.connection, today.isoformat()),
        }
    )
    latest = service.connection.execute(
        "SELECT occurred_on, duration_min FROM session "
        "WHERE voided = 0 AND duration_min IS NOT NULL "
        "ORDER BY occurred_on DESC, created_at DESC LIMIT 1"
    ).fetchone()
    if latest is not None:
        blocks.append(
            {
                "capability": "latest_session_duration",
                "status": "ok",
                "data": {
                    "occurred_on": latest["occurred_on"],
                    "duration_min": latest["duration_min"],
                },
            }
        )
        tools.append("latest_session_duration")
    duration_numbers = () if latest is None else (str(latest["duration_min"]),)
    return blocks, envelopes, tools, duration_numbers


def run_chat(
    service: IntelligenceService,
    client: ChatClient,
    messages: list[dict[str, Any]],
) -> ChatResult:
    """Answer one conversational turn from a fresh read-only fact dossier.

    Tool calling is deliberately not used in the first server/web slice: some providers stall on
    it. Every capability is available as structured facts instead.

    The dossier is reused while the data does not move, so a multi-turn conversation pays the
    2-second build once rather than per turn. Freshness is unchanged: any write bumps the snapshot
    key and the next turn rebuilds.
    """
    today = dt.date.today()
    start = (today - dt.timedelta(days=6)).isoformat()
    key = _dossier_key(service, today)
    dossier = None
    if key is not None:
        with _DOSSIER_CACHE_LOCK:
            dossier = _DOSSIER_CACHE.get(key)
            if dossier is not None:
                _DOSSIER_CACHE.move_to_end(key)
    if dossier is None:
        dossier = _build_dossier(service, today, start)
        if key is not None:
            # A build can write: get_longevity_assessment rebuilds the cardio classification cache
            # once after an import. Store under the snapshot a later turn will compute, or that
            # single write would invalidate every dossier it builds.
            store_key = _dossier_key(service, today) or key
            with _DOSSIER_CACHE_LOCK:
                _DOSSIER_CACHE[store_key] = dossier
                _DOSSIER_CACHE.move_to_end(store_key)
                while len(_DOSSIER_CACHE) > _DOSSIER_CACHE_MAX:
                    _DOSSIER_CACHE.popitem(last=False)
    blocks, cached_envelopes, cached_tools, duration_numbers = dossier
    # The truncation pops from a copy; the cached list has to stay whole.
    blocks = _fit_blocks(blocks)
    # Envelopes and tools are mutated by a fetch below. They must start as copies too, or one
    # turn's fetch would attach its evidence and capability name to every later turn that reuses
    # this snapshot — numbers and provenance would then describe facts the prompt never carried.
    envelopes = list(cached_envelopes)
    tools = list(cached_tools)
    history = "\n".join(
        f"{message['role']}: {message['content']}" for message in messages[-10:]
    )
    sessions = _session_index(service)
    prompt = _answer_prompt(history, blocks, sessions, allow_fetch=bool(FETCH_CAPABILITIES))
    response = client.complete(prompt, system=CHAT_SYSTEM_PROMPT)

    # The model may ask for facts the dossier does not carry, and Python validates and executes
    # each request. Two fetches is the bound: a chain longer than that costs another full prompt
    # (~6.7k tokens) per step and has not been needed. A refused, failed or repeated request still
    # gets an answer from the facts at hand, so the round trips never cost the athlete the answer.
    spent_before_answer = 0
    fetch_exchanges: list[dict[str, Any]] = []
    requested: set[tuple[str, str]] = set()
    while len(fetch_exchanges) < MAX_FETCHES:
        request = _parse_fetch(response.text)
        if request is None:
            break
        name, payload = request
        fingerprint = (name, json.dumps(payload, sort_keys=True, default=str))
        if fingerprint in requested:
            # The model asked for what it already has. Ask once without the menu so the turn still
            # ends in an answer; the bound is unchanged because this call cannot fetch again.
            prompt = _answer_prompt(history, blocks, sessions, allow_fetch=False)
            response = client.complete(prompt, system=CHAT_SYSTEM_PROMPT)
            break
        requested.add(fingerprint)
        spent_before_answer += response.tokens or 0
        fetch_exchanges.append(_exchange(client, response, prompt, CHAT_SYSTEM_PROMPT))
        result = service.execute(INTERNAL_PRINCIPAL, name, payload)
        if result.ok:
            envelope = result.envelope
            envelopes.append(envelope)
            if name not in tools:
                tools.append(name)
            # A fetched capability replaces its compacted dossier block rather than joining it:
            # two versions of one capability in the same prompt is how a model contradicts itself.
            # A second fetch of the same capability is a different question about it (two windows,
            # two days), so it is kept beside the first and carries the request that produced it.
            fetched_block = {
                **prompt_facts(envelope, budget=FETCH_BLOCK_CHARS),
                "request": payload,
            }
            kept: list[dict[str, Any]] = []
            replaced = False
            for block in blocks:
                if (
                    not replaced
                    and block.get("capability") == name
                    and "request" not in block
                ):
                    replaced = True
                    continue
                kept.append(block)
            # Fetched facts go first so the dossier cap trims the least-relevant prefetched
            # blocks, never the facts the question was about.
            blocks = _fit_blocks([fetched_block, *kept])
        allow = len(fetch_exchanges) < MAX_FETCHES
        prompt = _answer_prompt(history, blocks, sessions, allow_fetch=allow)
        response = client.complete(prompt, system=CHAT_SYSTEM_PROMPT)
        if not allow:
            break
    return _result(
        client,
        response,
        envelopes,
        tools,
        prompt,
        duration_numbers,
        prior_tokens=spent_before_answer,
        fetch_exchanges=fetch_exchanges,
        system_prompt=CHAT_SYSTEM_PROMPT,
    )


REVIEW_CHAT_SYSTEM_PROMPT = SYSTEM_PROMPT + (
    " The athlete is asking follow-up questions about one completed session review. The prior "
    "review is your own earlier text, not a new source of facts: use it to understand the "
    "question, and say so if it disagrees with the facts."
)


def run_review_chat(
    client: ChatClient,
    messages: list[dict[str, Any]],
    envelope: Any,
    review: dict[str, Any],
) -> ChatResult:
    """Answer a follow-up about one session review from that session's own facts."""
    from strength_coach.intelligence.model.review import (
        MAX_REVIEW_FACTS_CHARS,
        ReviewValidationError,
    )

    blocks = [
        {
            "capability": envelope.capability,
            "status": envelope.status,
            "data": narrative_facts(envelope),
        },
        {"capability": "prior_review", "status": "ok", "data": review},
    ]
    facts = json.dumps(blocks, ensure_ascii=False, default=str)
    if len(facts) > MAX_REVIEW_FACTS_CHARS:
        raise ReviewValidationError(
            "the session facts are too large for a follow-up; narrow the session"
        )
    history = "\n".join(
        f"{message['role']}: {message['content']}" for message in messages[-10:]
    )
    prompt = (
        "Answer the latest athlete message using only these session facts and the prior review. "
        "If they do not cover it, say so. Return the JSON envelope with answer, suggestions and "
        "estimates.\n\nCONVERSATION:\n" + history + "\n\nFACTS:\n" + facts
    )
    response = client.complete(prompt, system=REVIEW_CHAT_SYSTEM_PROMPT)
    return _result(
        client,
        response,
        [envelope],
        [envelope.capability, "prior_review"],
        prompt,
        (json.dumps(review, ensure_ascii=False),),
    )


def _result(
    client: ChatClient,
    response: Any,
    envelopes: list[Any],
    tools: list[str],
    prompt: str,
    extra_numbers: tuple[str, ...] = (),
    prior_tokens: int = 0,
    fetch_exchanges: list[dict[str, Any]] | None = None,
    system_prompt: str = SYSTEM_PROMPT,
) -> ChatResult:
    structured = _parse_answer(response.text)
    if structured is None:
        if _parse_fetch(response.text) is not None:
            # A request where an answer was required. Showing the JSON to the athlete is worse
            # than saying plainly that the facts did not settle it.
            answer, suggestions = (
                "I could not answer that from the facts available. Try asking about a narrower "
                "period or a specific session.",
                [],
            )
        else:
            answer, suggestions = _split_suggestions(response.text)
        raw_estimates: list[Any] = []
    else:
        answer, suggestions, raw_estimates = structured
    estimates = normalize_estimates(
        raw_estimates,
        model=response.model or client.model,
        facts=[envelope.as_dict() for envelope in envelopes],
    )
    exchange = _exchange(client, response, prompt, system_prompt)
    raw: dict[str, Any] = {
        "model": getattr(response, "model", getattr(client, "model", None)),
        **exchange,
    }
    if fetch_exchanges:
        # The turn made more than one call. The top-level request/response stay the answer call the
        # view already shows; the fetch requests that preceded it are recorded beside them, so the
        # disclosure does not present one request next to a token count covering several.
        raw["fetch"] = fetch_exchanges
    return ChatResult(
        answer,
        prior_tokens + (response.tokens or 0),
        tools,
        number_warnings(answer, envelopes, tuple(extra_numbers) + estimate_values(estimates)),
        suggestions,
        raw,
        estimates,
    )


def _exchange(
    client: ChatClient, response: Any, prompt: str, system_prompt: str = SYSTEM_PROMPT
) -> dict[str, Any]:
    """One model call as the raw disclosure shows it: request beside response."""
    request_messages: list[dict[str, Any]] = []
    if system_prompt:
        request_messages.append({"role": "system", "content": system_prompt})
    request_messages.append({"role": "user", "content": prompt})
    return {
        "request": getattr(response, "request", None)
        or {"model": getattr(client, "model", None), "messages": request_messages},
        "response": getattr(response, "response", None)
        or {
            "choices": [{"message": {"content": response.text}}],
            "usage": {"total_tokens": response.tokens},
        },
    }


def _json_object(text: str) -> dict[str, Any] | None:
    """The first JSON object in a model reply, or None when there is not one."""
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _parse_answer(
    text: str,
) -> tuple[str, list[str], list[Any]] | None:
    """Parse the JSON envelope; None means use the prose/suggestions fallback."""
    data = _json_object(text)
    if data is None:
        return None
    answer = data.get("answer")
    if not isinstance(answer, str) or not answer.strip():
        return None
    raw_suggestions = data.get("suggestions", [])
    suggestions = (
        [item.strip() for item in raw_suggestions if isinstance(item, str) and item.strip()][:6]
        if isinstance(raw_suggestions, list) else []
    )
    raw_estimates = data.get("estimates", [])
    if not isinstance(raw_estimates, list):
        raw_estimates = []
    return answer.strip(), suggestions, raw_estimates


def _split_suggestions(text: str) -> tuple[str, list[str]]:
    match = re.search(
        r"(?im)^\s*(?:\*\*)?Suggestions \(not applied\)(?:\*\*)?\s*:?\s*$", text
    )
    if match is None:
        return text.strip(), []
    answer = text[: match.start()].strip()
    items = []
    for line in text[match.end() :].splitlines():
        item = re.sub(r"^\s*(?:[-*]|\d+[.)])\s*", "", line).strip()
        if item:
            items.append(item)
    return answer, items[:6]

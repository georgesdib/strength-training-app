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


SYSTEM_PROMPT = (
    "You are a training assistant. Answer only from the supplied training facts. Never prescribe "
    "a load or plan or give medical advice. Return JSON only with keys answer (string), "
    "suggestions (array of 0-6 strings) and estimates (array of 0-6 objects with field, label, "
    "value, unit and optional basis). Every digit in answer must appear in the facts or in "
    "estimates. field is one of e1rm_kg, readiness.score or load_kg when it applies; otherwise "
    "omit field and use a label. Any number you compute that is not in the facts belongs in "
    "estimates. Keep answer under 200 words. Suggestions are proposals and are never applied."
)

CAPABILITY_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "training_data",
        "description": (
            "Read one capability. name is one of: get_weekly_review, get_training_overview, "
            "get_exercise_progression (exercise_id), get_readiness_history (from, to, fields), "
            "get_session_details (workout_id or session_id), get_prescription (for_date or "
            "prescription_id), get_programme_block_summary (as_of, block_weeks), "
            "get_adherence_analysis (weeks or from/to), compare_training_periods, get_vbt_analysis, "
            "get_longevity_assessment (as_of, include_time_in_zone, include_patterns) for aerobic "
            "activity, VO2max and per-pattern volume headroom."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "payload": {"type": "object"},
            },
            "required": ["name", "payload"],
        },
    },
}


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
    *,
    max_rounds: int = 4,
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
    blocks, envelopes, tools, duration_numbers = dossier
    # The truncation below pops from the list; the cached copy has to stay whole.
    blocks = list(blocks)
    truncated = False
    while len(json.dumps(blocks, ensure_ascii=False, default=str)) > 18_000 and len(blocks) > 1:
        blocks.pop()
        truncated = True
    if truncated:
        blocks.append({"note": "dossier truncated; ask about a narrower window for more detail"})
    facts = json.dumps(blocks, ensure_ascii=False, default=str)
    history = "\n".join(
        f"{message['role']}: {message['content']}" for message in messages[-10:]
    )
    prompt = (
        "Answer the latest athlete message using only these facts. If the facts do not cover it, "
        "say so. Return the JSON envelope with answer, suggestions and estimates.\n\n"
        + "CONVERSATION:\n" + history + "\n\nFACTS:\n" + facts
    )
    response = client.complete(prompt, system=SYSTEM_PROMPT)
    return _result(client, response, envelopes, tools, prompt, duration_numbers)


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
) -> ChatResult:
    structured = _parse_answer(response.text)
    if structured is None:
        answer, suggestions = _split_suggestions(response.text)
        raw_estimates: list[Any] = []
    else:
        answer, suggestions, raw_estimates = structured
    estimates = normalize_estimates(
        raw_estimates,
        model=response.model or client.model,
        facts=[envelope.as_dict() for envelope in envelopes],
    )
    request_messages: list[dict[str, Any]] = []
    if SYSTEM_PROMPT:
        request_messages.append({"role": "system", "content": SYSTEM_PROMPT})
    request_messages.append({"role": "user", "content": prompt})
    raw_request = getattr(response, "request", None) or {
        "model": getattr(client, "model", None),
        "messages": request_messages,
    }
    raw_response = getattr(response, "response", None) or {
        "choices": [{"message": {"content": response.text}}],
        "usage": {"total_tokens": response.tokens},
    }
    return ChatResult(
        answer,
        response.tokens,
        tools,
        number_warnings(answer, envelopes, tuple(extra_numbers) + estimate_values(estimates)),
        suggestions,
        {
            "model": getattr(response, "model", getattr(client, "model", None)),
            "request": raw_request,
            "response": raw_response,
        },
        estimates,
    )


def _parse_answer(
    text: str,
) -> tuple[str, list[str], list[Any]] | None:
    """Parse the JSON envelope; None means use the prose/suggestions fallback."""
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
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

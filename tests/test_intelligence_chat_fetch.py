"""Chat fetch: one validated capability request per turn, with a graceful fallback."""

from __future__ import annotations

import json

from intelligence_support import seed_store, service

from strength_coach.agents.client import LLMResponse
from strength_coach.intelligence.model import chat


class _ScriptedClient:
    """Returns queued replies; the last one repeats if the turn asks again."""

    model = "fake-chat"

    def __init__(self, *texts: str):
        self._texts = list(texts)
        self.prompts: list[str] = []

    @property
    def calls(self) -> int:
        return len(self.prompts)

    def complete(self, prompt, *, system=None):
        self.prompts.append(prompt)
        text = self._texts.pop(0) if len(self._texts) > 1 else self._texts[0]
        return LLMResponse(text=text, model=self.model, tokens=10)


def _answer(text="Answered."):
    return json.dumps({"answer": text, "suggestions": [], "estimates": []})


def _fetch(capability, payload=None):
    return json.dumps({"fetch": {"capability": capability, "payload": payload or {}}})


def _turn(store, client):
    return chat.run_chat(
        service(store.connection), client, [{"role": "user", "content": "Why was that session short?"}]
    )


def _session_id(store):
    row = store.connection.execute("SELECT session_id FROM session LIMIT 1").fetchone()
    return row["session_id"]


def test_a_fetch_request_is_executed_and_then_answered():
    store = seed_store()
    try:
        client = _ScriptedClient(
            _fetch("get_session_details", {"session_id": _session_id(store)}), _answer("Because.")
        )
        result = _turn(store, client)

        assert client.calls == 2
        assert "get_session_details" in result.tools
        assert result.answer == "Because."
        assert result.tokens == 20  # both calls are charged
        # The second prompt carries the fetched facts; the first carried the menu.
        assert "RECENT SESSIONS" in client.prompts[0]
        assert '"capability": "get_session_details"' in client.prompts[1]
    finally:
        store.close()


def test_the_weekly_review_can_be_fetched_for_depth():
    """The weekly block keeps its headline only; this is the path to its sections."""
    store = seed_store()
    try:
        client = _ScriptedClient(_fetch("get_weekly_review", {}), _answer("Deep answer."))
        result = _turn(store, client)

        assert client.calls == 2
        assert result.tools.count("get_weekly_review") == 1
        assert result.answer == "Deep answer."
        second = json.loads(client.prompts[1].split("FACTS:", 1)[1].strip())
        assert [block["capability"] for block in second].count("get_weekly_review") == 1
    finally:
        store.close()


def test_the_raw_disclosure_records_the_fetch_call():
    store = seed_store()
    try:
        client = _ScriptedClient(
            _fetch("get_session_details", {"session_id": _session_id(store)}), _answer("Because.")
        )
        result = _turn(store, client)

        assert set(result.raw) == {"model", "request", "response", "fetch"}
        shown = result.raw["request"]["messages"][-1]["content"]
        fetched = result.raw["fetch"]["request"]["messages"][-1]["content"]
        assert shown != fetched
        assert result.tokens == 20
    finally:
        store.close()


def test_a_single_call_turn_has_no_fetch_entry():
    store = seed_store()
    try:
        result = _turn(store, _ScriptedClient(_answer("Two sessions.")))
        assert "fetch" not in result.raw
    finally:
        store.close()


def test_a_capability_outside_the_menu_is_not_executed():
    store = seed_store()
    try:
        client = _ScriptedClient(_fetch("get_vbt_analysis", {}))
        result = _turn(store, client)

        # Refused as a request, so it is just prose and the turn stays single-call.
        assert client.calls == 1
        assert "get_vbt_analysis" not in result.tools
    finally:
        store.close()


def test_an_invalid_payload_still_produces_an_answer():
    store = seed_store()
    try:
        # get_session_details needs exactly one id; an empty payload is rejected by the capability.
        client = _ScriptedClient(_fetch("get_session_details", {}), _answer("Not covered."))
        result = _turn(store, client)

        assert client.calls == 2
        assert "get_session_details" not in result.tools
        assert result.answer == "Not covered."
    finally:
        store.close()


def test_a_second_fetch_is_never_executed():
    store = seed_store()
    try:
        client = _ScriptedClient(
            _fetch("get_prescription", {}), _fetch("get_prescription", {}), _answer("never reached")
        )
        result = _turn(store, client)

        # Two calls, one fetch. The answer prompt no longer offers the menu, so a request there
        # becomes a plain fallback sentence rather than JSON shown to the athlete.
        assert client.calls == 2
        assert result.tools.count("get_prescription") == 1
        assert result.answer.startswith("I could not answer that")
        assert "Allowed capabilities" not in client.prompts[1]
    finally:
        store.close()


def test_ordinary_turns_stay_single_call():
    store = seed_store()
    try:
        client = _ScriptedClient(_answer("Two sessions."))
        result = _turn(store, client)

        assert client.calls == 1
        assert result.answer == "Two sessions."
        assert result.tokens == 10
    finally:
        store.close()


def test_the_menu_can_be_switched_off(monkeypatch):
    monkeypatch.setattr(chat, "FETCH_CAPABILITIES", {})
    store = seed_store()
    try:
        client = _ScriptedClient(_fetch("get_prescription", {}), _answer("Answered."))
        _turn(store, client)

        assert client.calls == 1
        assert "Allowed capabilities" not in client.prompts[0]
    finally:
        store.close()

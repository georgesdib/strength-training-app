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
        assert isinstance(result.raw["fetch"], list)
        shown = result.raw["request"]["messages"][-1]["content"]
        fetched = result.raw["fetch"][0]["request"]["messages"][-1]["content"]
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


def test_two_different_fetches_run_in_one_turn():
    store = seed_store()
    try:
        client = _ScriptedClient(
            _fetch("get_session_details", {"session_id": _session_id(store)}),
            _fetch("get_prescription", {}),
            _answer("Both."),
        )
        result = _turn(store, client)

        assert client.calls == 3
        assert {"get_session_details", "get_prescription"} <= set(result.tools)
        assert result.answer == "Both."
        second = json.loads(client.prompts[2].split("FACTS:", 1)[1].strip())
        names = [block["capability"] for block in second]
        assert {"get_session_details", "get_prescription"} <= set(names)
    finally:
        store.close()


def test_two_windows_of_one_capability_keep_both_blocks():
    """Two fetches of one capability are two questions about it, not a replacement."""
    store = seed_store()
    try:
        client = _ScriptedClient(
            _fetch("get_readiness_history", {"from": "2026-10-01", "to": "2026-10-14"}),
            _fetch("get_readiness_history", {"from": "2026-10-15", "to": "2026-10-28"}),
            _answer("Compared."),
        )
        result = _turn(store, client)

        assert client.calls == 3
        assert result.tools.count("get_readiness_history") == 1
        second = json.loads(client.prompts[2].split("FACTS:", 1)[1].strip())
        readiness = [b for b in second if b.get("capability") == "get_readiness_history"]
        assert len(readiness) == 2
        windows = {json.dumps(b.get("request"), sort_keys=True) for b in readiness}
        assert len(windows) == 2
    finally:
        store.close()


def test_a_third_request_is_ignored():
    store = seed_store()
    try:
        client = _ScriptedClient(
            _fetch("get_session_details", {"session_id": _session_id(store)}),
            _fetch("get_prescription", {}),
            _fetch("get_readiness_history", {"from": "2026-09-01", "to": "2026-12-01"}),
        )
        result = _turn(store, client)

        # The cap is two: the third request is never executed and its text never becomes the answer.
        assert client.calls == 3
        assert "get_readiness_history" not in result.tools
        assert result.answer.startswith("I could not answer that")
    finally:
        store.close()


def test_a_repeated_request_ends_in_an_answer():
    store = seed_store()
    try:
        client = _ScriptedClient(
            _fetch("get_prescription", {}), _fetch("get_prescription", {}), _answer("Answered.")
        )
        result = _turn(store, client)

        # The duplicate is not re-executed; the turn asks once more without the menu and answers.
        assert client.calls == 3
        assert result.tools.count("get_prescription") == 1
        assert result.answer == "Answered."
        assert "Allowed capabilities" not in client.prompts[2]
    finally:
        store.close()


def test_a_fetch_never_contaminates_the_cached_dossier(tmp_path, monkeypatch):
    """A fetch appends to this turn only; a later cached turn keeps the dossier's provenance."""
    store = seed_store(path=tmp_path / "coach.db")
    try:
        captured: list[list[str]] = []
        real_result = chat._result

        def spy(*args, **kwargs):
            captured.append([item.capability for item in args[2]])
            return real_result(*args, **kwargs)

        monkeypatch.setattr(chat, "_result", spy)

        first = _turn(
            store,
            _ScriptedClient(
                _fetch("get_session_details", {"session_id": _session_id(store)}),
                _answer("Because."),
            ),
        )
        assert "get_session_details" in first.tools

        second_client = _ScriptedClient(_answer("Still fine."))
        second = _turn(store, second_client)

        assert second_client.calls == 1
        assert second.tokens == 10
        assert "get_session_details" not in second.tools
        assert "get_session_details" not in captured[-1]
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

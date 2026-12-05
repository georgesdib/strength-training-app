"""Web chat: token accounting must reach the daily budget."""

from __future__ import annotations

import json
import threading
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest
from intelligence_support import enabled_config

from strength_coach.agents.client import LLMResponse
from strength_coach.intelligence import config as intelligence_config
from strength_coach.intelligence.model.narrative import daily_tokens_used
from strength_coach.store import db
from strength_coach.web import server


class FakeClient:
    model = "fake-chat"

    def complete(self, prompt, *, system=None):
        return LLMResponse(text="Two sessions this week.", model=self.model, tokens=42)


@pytest.fixture()
def web(tmp_path: Path, monkeypatch):
    path = tmp_path / "coach.db"
    db.Store(path).close()
    monkeypatch.setattr(
        server, "load_settings", lambda: SimpleNamespace(enabled=True, daily_tokens=150_000)
    )
    monkeypatch.setattr(server, "build_client", lambda settings=None: FakeClient())
    monkeypatch.setattr(
        intelligence_config, "load_config", lambda path=None: enabled_config()
    )
    httpd = server.create_server(path, "127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}", path
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_chat_returns_labelled_estimates(web, monkeypatch):
    class EstimateClient:
        model = "fake-chat"

        def complete(self, prompt, *, system=None):
            return LLMResponse(
                text=json.dumps({
                    "answer": "The estimate is 105 kg.",
                    "suggestions": [],
                    "estimates": [{
                        "field": "e1rm_kg", "label": "Bench e1RM",
                        "value": 105, "unit": "kg",
                    }],
                }),
                model=self.model,
                tokens=8,
            )

    monkeypatch.setattr(server, "build_client", lambda settings=None: EstimateClient())
    base, _ = web
    request = urllib.request.Request(
        base + "/api/intelligence/chat",
        data=json.dumps({"messages": [{"role": "user", "content": "Estimate?"}]}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        body = json.loads(response.read().decode())
    assert response.status == 200
    assert body["estimates"][0]["label"] == "Bench e1RM"
    assert body["estimates"][0]["model"] == "fake-chat"
    assert body["warnings"] == []


class TwoFetchClient:
    """A turn that fetches twice through the HTTP route: the seam the unit tests miss."""

    model = "fake-chat"

    def __init__(self):
        self.calls = 0

    def complete(self, prompt, *, system=None):
        self.calls += 1
        if self.calls == 1:
            text = json.dumps({"fetch": {"capability": "get_prescription", "payload": {}}})
            return LLMResponse(text=text, model=self.model, tokens=5)
        if self.calls == 2:
            text = json.dumps(
                {
                    "fetch": {
                        "capability": "get_readiness_history",
                        "payload": {"from": "2026-01-01", "to": "2026-02-01"},
                    }
                }
            )
            return LLMResponse(text=text, model=self.model, tokens=6)
        text = json.dumps({"answer": "Both fetched.", "suggestions": [], "estimates": []})
        return LLMResponse(text=text, model=self.model, tokens=7)


def test_chat_returns_a_two_fetch_turn_end_to_end(web, monkeypatch):
    """The route, the JSON shape and the budget must all carry a two-fetch turn."""
    monkeypatch.setattr(server, "build_client", lambda settings=None: TwoFetchClient())
    base, path = web
    request = urllib.request.Request(
        base + "/api/intelligence/chat",
        data=json.dumps(
            {"messages": [{"role": "user", "content": "Was that session as hard as prescribed?"}]}
        ).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        body = json.loads(response.read().decode())

    assert response.status == 200
    assert body["answer"] == "Both fetched."
    assert body["tokens"] == 18  # every call is charged, including both fetches
    assert isinstance(body["raw"]["fetch"], list) and len(body["raw"]["fetch"]) == 2
    assert [entry["request"]["messages"][-1]["role"] for entry in body["raw"]["fetch"]] == [
        "user",
        "user",
    ]
    assert {"get_prescription", "get_readiness_history"} <= set(body["tools"])
    assert "Authorization" not in json.dumps(body["raw"])

    store = db.Store(path)
    try:
        assert daily_tokens_used(store.connection) == 18
        row = store.connection.execute("SELECT llm_tokens FROM run").fetchone()
        assert row["llm_tokens"] == 18
    finally:
        store.close()


def test_chat_tokens_increase_the_daily_budget(web):
    base, path = web
    request = urllib.request.Request(
        base + "/api/intelligence/chat",
        data=json.dumps({"messages": [{"role": "user", "content": "How was this week?"}]}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        body = json.loads(response.read().decode())
    assert response.status == 200
    assert body["tokens"] == 42
    assert body["raw"]["model"] == "fake-chat"
    assert body["raw"]["request"]["messages"][-1]["content"].startswith(
        "Answer the latest athlete message"
    )
    assert body["raw"]["response"]["usage"]["total_tokens"] == 42
    assert "Authorization" not in json.dumps(body["raw"])
    store = db.Store(path)
    try:
        assert daily_tokens_used(store.connection) == 42
        row = store.connection.execute("SELECT llm_tokens FROM run").fetchone()
        assert row["llm_tokens"] == 42
    finally:
        store.close()

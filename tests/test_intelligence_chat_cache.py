"""Chat dossier cache: reuse while the data is still, rebuild when it moves."""

from __future__ import annotations

from intelligence_support import seed_store, service

from strength_coach.agents.client import LLMResponse
from strength_coach.intelligence.model import chat


class _Client:
    model = "fake-chat"

    def complete(self, prompt, *, system=None):
        return LLMResponse(text='{"answer": "ok"}', model=self.model, tokens=1)


class _Counter:
    """Counts the capability executions a dossier build performs."""

    def __init__(self, svc):
        self._execute = svc.execute
        self.names: list[str] = []
        svc.execute = self._call

    def _call(self, principal, name, payload, **kwargs):
        self.names.append(name)
        return self._execute(principal, name, payload, **kwargs)


def _turn(svc):
    chat.run_chat(svc, _Client(), [{"role": "user", "content": "How was the week?"}])


def test_the_dossier_is_built_once_per_snapshot(tmp_path):
    store = seed_store(path=tmp_path / "coach.db")
    try:
        svc = service(store.connection)
        counter = _Counter(svc)

        _turn(svc)
        first = len(counter.names)
        assert first > 0

        _turn(svc)
        assert len(counter.names) == first
    finally:
        store.close()


def test_a_write_rebuilds_the_dossier(tmp_path):
    store = seed_store(path=tmp_path / "coach.db")
    try:
        svc = service(store.connection)
        counter = _Counter(svc)
        _turn(svc)
        first = len(counter.names)

        # Any write moves the snapshot: the chat must not answer from a stale dossier.
        store.connection.execute("CREATE TEMP TABLE cache_probe (x INTEGER)")
        store.connection.execute("INSERT INTO cache_probe VALUES (1)")

        _turn(svc)
        assert len(counter.names) == first * 2
    finally:
        store.close()


def test_an_in_memory_database_is_never_cached():
    store = seed_store()
    try:
        svc = service(store.connection)
        counter = _Counter(svc)

        _turn(svc)
        first = len(counter.names)
        _turn(svc)

        assert len(counter.names) == first * 2
    finally:
        store.close()

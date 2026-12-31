from __future__ import annotations

import datetime as dt
import os
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import make_training

from strength_coach import settings_profile
from strength_coach.prescribe import rust_context, rust_export, rust_prescriber
from strength_coach.store import db, importer, repositories

ROOT = Path(__file__).resolve().parents[1]
RUST_CLI = ROOT / "rust" / "target" / "release" / "resolver-cli"
REQUIRE_CLI = (
    os.environ.get("REQUIRE_RUST_CLI") == "1" or os.environ.get("CI") == "true"
)
requires_cli = pytest.mark.skipif(
    not RUST_CLI.exists() and not REQUIRE_CLI,
    reason="release resolver-cli not built (cargo build --release in rust/)",
)

ROWS = [
    {"Date": day, "Exercise": "Trap Bar Deadlift", "Weight_Used": "180",
     "RIR": "2", "Reps_Done": "3"}
    for day in ("2024-01-01", "2024-01-08", "2024-01-15")
]


@contextmanager
def store_with():
    training = make_training(ROWS)
    store = db.Store(":memory:")
    try:
        importer.import_export(
            store.connection, training,
            training_sha256=importer.sha256_frame(training),
        )
        repositories.append_athlete_profile(
            store.connection,
            effective_from="2024-01-01",
            block_start_date="2024-01-01",
            competition_date="2024-03-01",
        )
        yield store
    finally:
        store.close()


def test_context_cli_uses_narrow_mode(monkeypatch):
    calls = []

    def run(cli_path, timeout_seconds, document, *args):
        calls.append((cli_path, timeout_seconds, document, args))
        return {"schema_version": 25}

    monkeypatch.setattr(rust_prescriber, "_run_rust_process", run)
    document = {"schema_version": 25, "date": "2026-12-31"}
    result = rust_prescriber.run_rust_context_cli("resolver-cli", 4, document)

    assert result == {"schema_version": 25}
    assert calls == [("resolver-cli", 4, document, ("--context-only",))]


def _stub_core_settings(monkeypatch) -> None:
    settings = SimpleNamespace(
        rust_enabled=True, rust_cli_path="resolver-cli", rust_timeout_seconds=4
    )
    monkeypatch.setattr(
        rust_context.ResolverSettings, "load", staticmethod(lambda conn, day: settings)
    )
    monkeypatch.setattr(
        rust_export,
        "build_read_only_context_document",
        lambda conn, for_date: {"schema_version": 25},
    )


def test_read_only_context_returns_and_validates_core_facts(monkeypatch):
    _stub_core_settings(monkeypatch)
    monkeypatch.setattr(
        rust_prescriber,
        "run_rust_context_cli",
        lambda *args: {
            "schema_version": 25,
            "competition_window": "peak",
            "active_injury_regions": ["low_back"],
        },
    )
    result = rust_context.read_only_context(None, "2024-01-15")
    assert result["competition_window"] == "peak"
    assert result["active_injury_regions"] == ["low_back"]


@pytest.mark.parametrize(
    "payload",
    [
        {"schema_version": 24, "competition_window": "peak", "active_injury_regions": []},
        {"schema_version": 25, "competition_window": "unknown", "active_injury_regions": []},
        {"schema_version": 25, "competition_window": "peak", "active_injury_regions": "low_back"},
    ],
)
def test_read_only_context_rejects_malformed_core_output(monkeypatch, payload):
    _stub_core_settings(monkeypatch)
    monkeypatch.setattr(
        rust_prescriber,
        "run_rust_context_cli",
        lambda *args: payload,
    )
    with pytest.raises(ValueError):
        rust_context.read_only_context(None, "2024-01-15")


def test_read_only_context_document_is_narrow(monkeypatch):
    seen: dict[str, object] = {}
    original = rust_export._safety_document

    def capture(*args, **kwargs):
        seen["candidates"] = kwargs.get("candidates")
        return original(*args, **kwargs)

    monkeypatch.setattr(rust_export, "_safety_document", capture)
    monkeypatch.setattr(
        rust_export,
        "build_document",
        lambda *args, **kwargs: pytest.fail("the narrow export must not build a session"),
    )
    with store_with() as store:
        document = rust_export.build_read_only_context_document(
            store.connection, for_date="2024-01-15"
        )
    assert document["schema_version"] == rust_export.SCHEMA_VERSION
    assert seen["candidates"] == []
    assert {"calendar", "undulation", "competition", "safety"} <= set(document)
    for key in ("slots", "history", "volume", "constraints", "choose_one_groups"):
        assert key not in document


@requires_cli
def test_context_cli_round_trips_an_exported_document():
    today = dt.date.today().isoformat()
    with store_with() as store:
        conn = store.connection
        repositories.append_symptom(
            conn, logged_on=today, timing="pre_session", region="low_back", level=1
        )
        settings_profile.save(
            conn,
            set_values={
                "rust_resolver.enabled": True,
                "rust_resolver.cli_path": str(RUST_CLI),
            },
            effective_from="2000-01-01",
        )
        result = rust_context.read_only_context(conn, today)
    assert result["schema_version"] == rust_export.SCHEMA_VERSION
    assert isinstance(result["block_week"], int)
    assert result["competition_window"] in {"none", "peak", "taper"}
    assert "low_back" in result["active_injury_regions"]


def test_server_block_week_uses_the_core_context_flag_on(monkeypatch):
    from strength_coach.prescribe.resolver_settings import ResolverSettings
    from strength_coach.web import server as web_server

    monkeypatch.setattr(
        ResolverSettings,
        "load",
        staticmethod(lambda conn, day: SimpleNamespace(rust_enabled=True)),
    )
    context = {"block_week": 7, "active_injury_regions": []}
    monkeypatch.setattr(
        rust_context, "read_only_context", lambda conn, day: context
    )
    monkeypatch.setattr(
        web_server.RuleContext,
        "from_store",
        staticmethod(lambda *args, **kwargs: pytest.fail("flag-on must not build RuleContext")),
    )
    week, core = web_server._programme_block_week(None, "2024-01-15")
    assert week == 7
    assert core is context


def test_server_block_week_keeps_rule_context_flag_off(monkeypatch):
    from strength_coach.prescribe.resolver_settings import ResolverSettings
    from strength_coach.web import server as web_server

    monkeypatch.setattr(
        ResolverSettings,
        "load",
        staticmethod(lambda conn, day: SimpleNamespace(rust_enabled=False)),
    )
    monkeypatch.setattr(
        web_server.RuleContext,
        "from_store",
        staticmethod(lambda *args, **kwargs: SimpleNamespace(block_week_index=3)),
    )
    week, core = web_server._programme_block_week(None, "2024-01-15")
    assert week == 3
    assert core is None

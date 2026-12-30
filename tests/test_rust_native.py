"""Native resolver shell loader + read-only deload adapter (issue #126).

The extension itself is built with maturin on the host and is not
present in CI, so these tests fake the module boundary: what they
pin is the fail-clear contract (missing/stale extension raises,
never falls back), the adapter's document/copy composition, and
the programme header wiring flag-on vs flag-off.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import make_training

from strength_coach import settings_profile
from strength_coach.features import deload as deload_feature
from strength_coach.features import programme
from strength_coach.prescribe import rust_export, rust_native
from strength_coach.store import db, importer, repositories

ROWS = [
    {"Date": "2024-01-01", "Exercise": "Trap Bar Deadlift", "Weight_Used": "180",
     "RIR": "2", "Reps_Done": "3"},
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
        )
        yield store
    finally:
        store.close()


def _fake_module(*, version=None, payload=None):
    return SimpleNamespace(
        schema_version=lambda: (
            rust_export.SCHEMA_VERSION if version is None else version
        ),
        deload_json=lambda _json: json.dumps(payload),
        run_json=lambda _json: "{}",
    )


def _scheduled_facts(owner_decision=None):
    return {
        "trigger": "scheduled",
        "block_week": 6,
        "applied": False,
        "evidence": {
            "kind": "scheduled",
            "event_id": "scheduled:2024-01-01:2024-02-05",
            "schedule_anchor": "2024-01-01",
            "window_starts_on": "2024-02-05",
            "window_ends_on": "2024-02-11",
            "block_week": 6,
            "every_weeks": 6,
            "postponed_until": None,
            "postponed_window_reached": False,
            "deferred_pending": False,
            "owner_decision": owner_decision,
            "owner_decision_id": 7 if owner_decision else None,
            "owner_decided_on": "2024-02-05" if owner_decision else None,
            "owner_reconsider_after": None,
        },
        "event_id": "scheduled:2024-01-01:2024-02-05",
        "schedule_anchor": "2024-01-01",
        "window_starts_on": "2024-02-05",
        "window_ends_on": "2024-02-11",
        "owner_decision": owner_decision,
        "owner_decision_id": 7 if owner_decision else None,
        "owner_decided_on": "2024-02-05" if owner_decision else None,
        "owner_reconsider_after": None,
    }


def test_load_native_missing_extension_fails_clear(monkeypatch) -> None:
    def missing(_name):
        raise ImportError("No module named 'strength_resolver_native'")

    monkeypatch.setattr(rust_native.importlib, "import_module", missing)
    with pytest.raises(rust_native.RustNativeError, match="maturin"):
        rust_native.load_native()


def test_load_native_stale_schema_fails_clear(monkeypatch) -> None:
    stale = _fake_module(version=rust_export.SCHEMA_VERSION - 1)
    monkeypatch.setattr(
        rust_native.importlib, "import_module", lambda _name: stale
    )
    with pytest.raises(rust_native.RustNativeError, match="stale"):
        rust_native.load_native()


def test_load_native_rejects_a_non_shell_module(monkeypatch) -> None:
    monkeypatch.setattr(
        rust_native.importlib, "import_module",
        lambda _name: SimpleNamespace(),
    )
    with pytest.raises(rust_native.RustNativeError, match="not the resolver"):
        rust_native.load_native()


def test_deload_preview_composes_copy_from_core_facts(monkeypatch) -> None:
    payload = {
        "applied": None,
        "suggestion": _scheduled_facts(),
        "scheduled": _scheduled_facts(),
        "evaluation": {
            "status": "not_activated",
            "trigger": None,
            "failures": [],
            "spinal": None,
            "local": None,
            "scheduled": {"status": "due"},
        },
    }
    seen: dict[str, Any] = {}

    def build_document(conn, *, for_date, session_type, deload_context):
        seen.update(
            for_date=for_date, session_type=session_type,
            presentation=deload_context.presentation,
        )
        return {"schema_version": rust_export.SCHEMA_VERSION}

    monkeypatch.setattr(rust_native, "load_native", lambda: _fake_module(payload=payload))
    monkeypatch.setattr(rust_export, "build_document", build_document)
    preview = rust_native.deload_preview(
        None, "2024-02-05", session_type="full_body_a"
    )
    assert seen == {
        "for_date": "2024-02-05",
        "session_type": "full_body_a",
        "presentation": "issuance",
    }
    assert preview.applied is None
    assert preview.scheduled is not None
    assert preview.scheduled.reason == (
        "scheduled deload (block week 6; every 6 weeks)"
    )
    assert preview.scheduled.window_starts_on == "2024-02-05"
    assert preview.evaluation["status"] == "not_activated"
    assert preview.evaluation["failures"] == []


def test_deload_preview_core_rejection_fails_clear(monkeypatch) -> None:
    payload = {
        "status": "error",
        "error": {"code": "invalid_input", "message": "bad document"},
    }
    monkeypatch.setattr(rust_native, "load_native", lambda: _fake_module(payload=payload))
    monkeypatch.setattr(
        rust_export, "build_document", lambda *a, **k: {"schema_version": 24}
    )
    with pytest.raises(rust_native.RustNativeError, match="bad document"):
        rust_native.deload_preview(None, "2024-02-05", session_type="full_body_a")


def _preview(owner_decision=None):
    scheduled = deload_feature.suggestion_decision_from_outcome(
        _scheduled_facts(owner_decision)
    )
    return rust_native.DeloadPreview(
        applied=None,
        suggestion=scheduled if owner_decision is None else None,
        scheduled=scheduled,
        evaluation={"status": "not_activated", "failures": []},
    )


def test_header_flag_on_uses_native_preview(monkeypatch) -> None:
    def forbidden(*_args, **_kwargs):
        raise AssertionError("python deload helpers must not run flag-on")

    monkeypatch.setattr(deload_feature, "reactive_decision", forbidden)
    monkeypatch.setattr(deload_feature, "scheduled_decision", forbidden)
    monkeypatch.setattr(rust_native, "deload_preview", lambda conn, date: _preview())
    with store_with() as store:
        settings_profile.save(
            store.connection,
            set_values={"rust_resolver.enabled": True},
            effective_from="2000-01-01",
        )
        header = programme.header(store.connection, "2024-02-05")
    assert header["deload"]["status"] == "suggested"
    assert header["deload"]["scheduled"]["pending"] is True
    assert header["deload"]["scheduled"]["window_starts_on"] == "2024-02-05"
    assert header["deload"]["evaluation"]["status"] == "not_activated"


def test_header_flag_on_dismissed_event_stays_visible(monkeypatch) -> None:
    monkeypatch.setattr(
        rust_native, "deload_preview",
        lambda conn, date: _preview(owner_decision="dismissed"),
    )
    with store_with() as store:
        settings_profile.save(
            store.connection,
            set_values={"rust_resolver.enabled": True},
            effective_from="2000-01-01",
        )
        header = programme.header(store.connection, "2024-02-05")
    assert header["deload"]["status"] == "none"
    assert header["deload"]["decision"] == "dismissed"
    assert header["deload"]["scheduled"]["decision_id"] == 7
    assert header["deload"]["scheduled"]["pending"] is False


def test_header_flag_on_missing_extension_fails_clear(monkeypatch) -> None:
    def missing(conn, date):
        raise rust_native.RustNativeError("native extension not installed")

    monkeypatch.setattr(rust_native, "deload_preview", missing)
    with store_with() as store:
        settings_profile.save(
            store.connection,
            set_values={"rust_resolver.enabled": True},
            effective_from="2000-01-01",
        )
        with pytest.raises(rust_native.RustNativeError):
            programme.header(store.connection, "2024-02-05")


def test_header_flag_off_never_touches_native(monkeypatch) -> None:
    def forbidden(conn, date):
        raise AssertionError("native preview must not run flag-off")

    monkeypatch.setattr(rust_native, "deload_preview", forbidden)
    with store_with() as store:
        header = programme.header(store.connection, "2024-01-15")
    assert header["deload"]["status"] == "none"

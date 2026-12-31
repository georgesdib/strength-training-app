from __future__ import annotations

from types import SimpleNamespace

from strength_coach.prescribe import rust_export, rust_prescriber, rust_volume


def test_volume_cli_uses_volume_only_mode(monkeypatch):
    calls = []

    def run(cli_path, timeout_seconds, document, *args):
        calls.append((cli_path, timeout_seconds, document, args))
        return {"schema_version": 25}

    monkeypatch.setattr(rust_prescriber, "_run_rust_process", run)
    document = {"schema_version": 25}
    result = rust_prescriber.run_rust_volume_cli("resolver-cli", 4, document)

    assert result == {"schema_version": 25}
    assert calls == [("resolver-cli", 4, document, ("--volume-only",))]


def test_read_only_volume_uses_core_and_checks_output(monkeypatch):
    settings = SimpleNamespace(
        rust_enabled=True, rust_cli_path="resolver-cli", rust_timeout_seconds=4
    )
    monkeypatch.setattr(
        rust_volume.ResolverSettings, "load", staticmethod(lambda conn, day: settings)
    )
    document = {"schema_version": 25, "session": {"date": "2026-12-31"}}
    monkeypatch.setattr(
        rust_export, "build_document", lambda *args, **kwargs: document
    )
    expected = {
        "schema_version": 25,
        "weekly_volume": {
            "groups": [], "band_low_total_sets": 0.0, "band_high_total_sets": 0.0
        },
        "under_mev": [],
        "exposure": {"signal": "unknown", "ratio": None, "abstain": [], "groups": []},
    }
    monkeypatch.setattr(
        rust_prescriber, "run_rust_volume_cli", lambda *args: expected
    )

    result = rust_volume.read_only_volume_facts(None, "2026-12-31", "squat")
    assert result == expected


def test_read_only_volume_rejects_mismatched_schema(monkeypatch):
    settings = SimpleNamespace(
        rust_enabled=True, rust_cli_path="resolver-cli", rust_timeout_seconds=4
    )
    monkeypatch.setattr(
        rust_volume.ResolverSettings, "load", staticmethod(lambda conn, day: settings)
    )
    monkeypatch.setattr(
        rust_export,
        "build_document",
        lambda *args, **kwargs: {"schema_version": 25},
    )
    monkeypatch.setattr(
        rust_prescriber,
        "run_rust_volume_cli",
        lambda *args: {
            "schema_version": 24,
            "weekly_volume": {
                "groups": [], "band_low_total_sets": 0.0, "band_high_total_sets": 0.0
            },
            "under_mev": [],
            "exposure": {"signal": "unknown", "ratio": None, "abstain": [], "groups": []},
        },
    )

    import pytest

    with pytest.raises(ValueError, match="mismatched schema"):
        rust_volume.read_only_volume_facts(None, "2026-12-31", "squat")

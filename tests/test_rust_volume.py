from __future__ import annotations

import datetime as dt
import os
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import make_training

from strength_coach import settings_profile
from strength_coach.prescribe import rust_export, rust_prescriber, rust_volume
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


def _core_settings(monkeypatch) -> None:
    settings = SimpleNamespace(
        rust_enabled=True, rust_cli_path="resolver-cli", rust_timeout_seconds=4
    )
    monkeypatch.setattr(
        rust_volume.ResolverSettings,
        "load",
        staticmethod(lambda conn, day: settings),
    )


def _valid_output(schema_version: int = 31) -> dict:
    return {
        "schema_version": schema_version,
        "weekly_volume": {
            "groups": [
                {"group": "hinge", "target_sets": 6.0, "done_sets": 2.0},
            ],
            "band_low_total_sets": 5.4,
            "band_high_total_sets": 6.6,
        },
        "under_mev": [
            {
                "group": "hinge",
                "mev": 6.0,
                "average_sets": 1.25,
                "weeks": 3,
                "status": "under",
                "blocked_region": None,
            }
        ],
        "exposure": {
            "acute_hard_sets": 2,
            "chronic_hard_sets": 4,
            "ratio": 2.0,
            "signal": "high",
            "abstain": [],
            "groups": [
                {
                    "group": "hinge",
                    "acute_hard_sets": 2,
                    "chronic_hard_sets": 4,
                    "baseline": 1.0,
                    "ratio": 2.0,
                    "signal": "high",
                }
            ],
        },
    }


def test_volume_cli_uses_volume_only_mode(monkeypatch):
    calls = []

    def run(cli_path, timeout_seconds, document, *args):
        calls.append((cli_path, timeout_seconds, document, args))
        return {"schema_version": 31}

    monkeypatch.setattr(rust_prescriber, "_run_rust_process", run)
    document = {"schema_version": 31, "date": "2026-12-31"}
    result = rust_prescriber.run_rust_volume_cli("resolver-cli", 4, document)

    assert result == {"schema_version": 31}
    assert calls == [("resolver-cli", 4, document, ("--volume-only",))]


def test_read_only_volume_uses_narrow_exporter_and_checks_output(monkeypatch):
    _core_settings(monkeypatch)
    document = {"schema_version": 31, "date": "2026-12-31"}
    monkeypatch.setattr(
        rust_export,
        "build_document",
        lambda *args, **kwargs: pytest.fail("the narrow volume export must not build a session"),
    )
    monkeypatch.setattr(
        rust_export,
        "build_read_only_volume_document",
        lambda *args, **kwargs: document,
    )
    expected = _valid_output()
    monkeypatch.setattr(
        rust_prescriber, "run_rust_volume_cli", lambda *args: expected
    )

    result = rust_volume.read_only_volume_facts(None, "2026-12-31", "squat")
    assert result == expected


def test_read_only_volume_requires_rust_flag(monkeypatch):
    settings = SimpleNamespace(
        rust_enabled=False, rust_cli_path="resolver-cli", rust_timeout_seconds=4
    )
    monkeypatch.setattr(
        rust_volume.ResolverSettings,
        "load",
        staticmethod(lambda conn, day: settings),
    )
    with pytest.raises(RuntimeError, match="requires the Rust resolver flag"):
        rust_volume.read_only_volume_facts(None, "2026-12-31")


def test_read_only_volume_rejects_mismatched_schema(monkeypatch):
    _core_settings(monkeypatch)
    monkeypatch.setattr(
        rust_export,
        "build_read_only_volume_document",
        lambda *args, **kwargs: {"schema_version": 31},
    )
    monkeypatch.setattr(
        rust_prescriber,
        "run_rust_volume_cli",
        lambda *args: _valid_output(25),
    )
    with pytest.raises(ValueError, match="mismatched schema"):
        rust_volume.read_only_volume_facts(None, "2026-12-31", "squat")


@pytest.mark.parametrize(
    "payload",
    [
        {"schema_version": 31},
        {
            **_valid_output(),
            "weekly_volume": {"groups": [], "band_low_total_sets": 0.0},
        },
        {**_valid_output(), "under_mev": [{"group": "hinge"}]},
        {
            **_valid_output(),
            "exposure": {
                "acute_hard_sets": 0,
                "chronic_hard_sets": 0,
                "ratio": None,
                "signal": "bogus",
                "abstain": [],
                "groups": [],
            },
        },
    ],
)
def test_read_only_volume_rejects_malformed_core_output(monkeypatch, payload):
    _core_settings(monkeypatch)
    monkeypatch.setattr(
        rust_export,
        "build_read_only_volume_document",
        lambda *args, **kwargs: {"schema_version": 31},
    )
    monkeypatch.setattr(
        rust_prescriber, "run_rust_volume_cli", lambda *args: payload
    )
    with pytest.raises(ValueError):
        rust_volume.read_only_volume_facts(None, "2026-12-31", "squat")


def test_read_only_volume_document_is_narrow(monkeypatch):
    monkeypatch.setattr(
        rust_export,
        "build_document",
        lambda *args, **kwargs: pytest.fail("the narrow volume export must not build a session"),
    )
    monkeypatch.setattr(
        rust_export,
        "_history_document",
        lambda *args, **kwargs: pytest.fail("the narrow volume export must not build history pools"),
    )
    with store_with() as store:
        document = rust_export.build_read_only_volume_document(
            store.connection, for_date="2024-01-15"
        )
    assert document["schema_version"] == rust_export.SCHEMA_VERSION
    assert set(document) == {
        "schema_version", "date", "continuity_sets", "breaks",
        "deload_applied_dates", "exemptions", "exercise_projection", "policy",
        "tolerance", "under_mev_enabled", "injury",
    }
    for key in ("slots", "history", "volume", "constraints", "choose_one_groups",
                "settings", "roadmap"):
        assert key not in document
    assert set(document["policy"]) == {"volume", "budget", "exposure"}
    assert "spinal" not in document["policy"]
    assert document["continuity_sets"]
    assert all(row["is_working_set"] for row in document["continuity_sets"])
    for row in document["continuity_sets"]:
        assert set(row) == {
            "set_id", "session_id", "exercise_id", "date", "rir", "is_working_set"
        }
    projection = document["exercise_projection"]
    assert set(projection["trap_bar_deadlift"]) == {
        "pattern", "volume_target_key", "primary_muscles", "taxonomy_flags",
    }
    assert set(document["injury"]) == {"symptom_rows", "injury_regions"}


def test_progress_dashboard_uses_rust_landmark_decisions(monkeypatch):
    from strength_coach.features import progress
    from strength_coach.prescribe import rust_volume
    from strength_coach.prescribe.resolver_settings import ResolverSettings

    monkeypatch.setattr(
        ResolverSettings,
        "load",
        staticmethod(lambda conn, day: SimpleNamespace(rust_enabled=True)),
    )
    monkeypatch.setattr(
        rust_volume,
        "read_only_volume_facts",
        lambda conn, day, session_type=None: {
            **_valid_output(),
            "under_mev": [
                {
                    "group": "hinge",
                    "mev": 6.0,
                    "average_sets": 1.25,
                    "weeks": 3,
                    "status": "under",
                    "blocked_region": None,
                }
            ],
        },
    )
    with store_with() as store:
        report = progress.dashboard(store.connection, "2024-01-15")
    rows = [row for row in report["volume"] if row["pattern"] == "hinge"]
    assert rows
    assert {row["status"] for row in rows} == {"under"}
    assert all(row["core_average"] == 1.25 for row in rows)


def test_period_comparison_uses_rust_landmark_decisions(monkeypatch):
    from strength_coach.intelligence.capabilities import compare
    from strength_coach.prescribe import rust_volume
    from strength_coach.prescribe.resolver_settings import ResolverSettings

    monkeypatch.setattr(
        ResolverSettings,
        "load",
        staticmethod(lambda conn, day: SimpleNamespace(rust_enabled=True)),
    )
    monkeypatch.setattr(
        rust_volume,
        "read_only_volume_facts",
        lambda conn, day, session_type=None: {
            **_valid_output(),
            "under_mev": [
                {
                    "group": "hinge",
                    "mev": 6.0,
                    "average_sets": 1.25,
                    "weeks": 3,
                    "status": "under",
                    "blocked_region": None,
                }
            ],
        },
    )
    request = compare.CompareRequest(
        start_a=dt.date(2024, 1, 1),
        end_a=dt.date(2024, 1, 15),
        start_b=dt.date(2024, 1, 1),
        end_b=dt.date(2024, 1, 15),
        metric="volume",
        exercise_id=None,
    )
    with store_with() as store:
        side = compare._side(
            store.connection, request, request.start_a, request.end_a
        )
    rows = [row for row in side["value"]["patterns"] if row["pattern"] == "hinge"]
    assert rows
    assert {row["status"] for row in rows} == {"under"}
    assert all(row["core_average"] == 1.25 for row in rows)


def test_exposure_endpoint_uses_rust_decision_facts(monkeypatch):
    from strength_coach.features import exposure as exposure_feature
    from strength_coach.prescribe import rust_volume
    from strength_coach.prescribe.resolver_settings import ResolverSettings
    from strength_coach.web import server as web_server

    monkeypatch.setattr(
        ResolverSettings,
        "load",
        staticmethod(lambda conn, day: SimpleNamespace(rust_enabled=True)),
    )
    facts = {
        "acute_hard_sets": 1,
        "chronic_hard_sets": 2,
        "ratio": 0.5,
        "signal": "low",
        "abstain": ["low_coverage"],
        "groups": [
            {
                "group": "hinge",
                "acute_hard_sets": 1,
                "chronic_hard_sets": 2,
                "baseline": 0.5,
                "ratio": 0.5,
                "signal": "low",
            }
        ],
    }
    monkeypatch.setattr(
        rust_volume,
        "read_only_volume_facts",
        lambda conn, day, session_type=None: {
            **_valid_output(),
            "exposure": facts,
        },
    )
    with store_with() as store:
        result = web_server.Handler._exposure(None, store.connection, "2024-01-15")
    assert result["signal"] == "low"
    assert result["ratio"] == 0.5
    assert result["abstain"] == ["low_coverage"]
    assert result["active"] is True
    assert result["groups"] == facts["groups"]
    cfg = exposure_feature.ExposureConfig.load()
    assert result["flags"]["effort_max_rir"] == cfg.effort_max_rir


@requires_cli
def test_volume_only_cli_round_trips_an_exported_document():
    with store_with() as store:
        conn = store.connection
        settings_profile.save(
            conn,
            set_values={
                "rust_resolver.enabled": True,
                "rust_resolver.cli_path": str(RUST_CLI),
            },
            effective_from="2000-01-01",
        )
        result = rust_volume.read_only_volume_facts(conn, "2024-01-15")
    assert result["schema_version"] == rust_export.SCHEMA_VERSION
    assert isinstance(result["weekly_volume"]["groups"], list)
    assert isinstance(result["under_mev"], list)
    assert result["exposure"]["signal"] in {"high", "normal", "low", "unknown"}

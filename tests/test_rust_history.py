"""Narrow Rust spinal and continuity paths (issue #145)."""

from __future__ import annotations

import datetime as dt
import json
import os
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import make_training
from test_summary_performance import PLAN

from strength_coach import settings_profile
from strength_coach.critique import facts as critique_facts
from strength_coach.features import continuity_calibration
from strength_coach.prescribe import (
    rust_continuity,
    rust_export,
    rust_read_only,
    rust_spinal,
)
from strength_coach.prescribe.config import Thresholds
from strength_coach.prescribe.resolver_settings import ResolverSettings
from strength_coach.rules import RuleContext, load_document, registry
from strength_coach.store import db, importer
from strength_coach.web.server import Handler

ROOT = Path(__file__).resolve().parents[1]
RUST_CLI = ROOT / "rust" / "target" / "release" / "resolver-cli"
REQUIRE_CLI = (
    os.environ.get("REQUIRE_RUST_CLI") == "1" or os.environ.get("CI") == "true"
)
requires_cli = pytest.mark.skipif(
    not RUST_CLI.exists() and not REQUIRE_CLI,
    reason="release resolver-cli not built (cargo build --release in rust/)",
)


def _rows() -> list[dict]:
    """Twenty 14-day returns, then a week with two sessions and odd sets."""
    start = dt.date(2024, 1, 1)
    rows = [
        {"Date": (start + dt.timedelta(days=14 * i)).isoformat(),
         "Exercise": "Trap Bar Deadlift", "Weight_Used": str(200 - 2 * i),
         "RIR": "2", "Reps_Done": "3"}
        for i in range(20)
    ]
    week = dt.date(2024, 10, 7)  # Monday
    for offset, exercise, load in (
        (0, "Trap Bar Deadlift", "180"), (0, "Competition Squat", "140"),
        (0, "Competition Squat", "0"), (2, "Trap Bar Deadlift", "150"),
        (2, "Trap Bar Deadlift", ""), (6, "Competition Squat", "120"),
    ):
        rows.append({
            "Date": (week + dt.timedelta(days=offset)).isoformat(),
            "Exercise": exercise, "Weight_Used": load, "RIR": "2", "Reps_Done": "5",
        })
    return rows


@contextmanager
def _store():
    training = make_training(_rows())
    store = db.Store(":memory:")
    try:
        importer.import_export(
            store.connection, training,
            training_sha256=importer.sha256_frame(training),
        )
        yield store
    finally:
        store.close()


def _enable(conn, **values) -> None:
    settings_profile.save(
        conn,
        set_values={
            "rust_resolver.enabled": True,
            "rust_resolver.cli_path": str(RUST_CLI),
            **values,
        },
        effective_from="2000-01-01",
        guard_confirmed=True,
        reason="test",
    )


def _no_full_document(monkeypatch) -> None:
    def fail(*args, **kwargs):
        raise AssertionError("narrow path built a full document")

    monkeypatch.setattr(rust_export, "build_document", fail)
    monkeypatch.setattr(rust_export, "_candidate", fail)


def test_documents_are_narrow_and_bounded(monkeypatch):
    _no_full_document(monkeypatch)
    with _store() as store:
        spinal = rust_export.build_read_only_spinal_document(
            store.connection, for_date="2024-10-09"
        )
        fit = rust_export.build_read_only_continuity_document(
            store.connection, for_date="2024-10-09"
        )
    assert set(spinal) == {
        "schema_version", "date", "sets", "exercises", "max_usable_reps",
        "policy", "cap", "set_factors", "intensity_factors",
    }
    assert set(fit) == {
        "schema_version", "date", "sets", "e1rm_applicable",
        "max_usable_reps", "tiers", "policy",
    }
    assert {row["date"] for row in spinal["sets"]} == {"2024-10-07", "2024-10-09"}
    assert min(row["date"] for row in fit["sets"]) == "2024-01-01"
    assert max(row["date"] for row in fit["sets"]) == "2024-10-09"


@requires_cli
@pytest.mark.parametrize("day", ["2024-10-07", "2024-10-09", "2024-10-13", "2024-10-14"])
def test_spinal_matches_flag_off_python(day):
    with _store() as store:
        conn = store.connection
        context = RuleContext.from_store(conn, end=day)
        rule = load_document().rule("PRG-SPINE-001")
        expected = registry.weekly_spinal_costs(rule, context).get(
            registry.iso_week(day), {"cost": 0.0, "exercises": {}}
        )
        _enable(conn)
        actual = rust_spinal.read_only_spinal(conn, day)
    assert actual.week == registry.iso_week(day)
    assert actual.cost == pytest.approx(expected["cost"])
    assert actual.weekly_costs()["exercises"] == expected["exercises"]
    assert actual.cap == float(registry.spinal_params(rule)["cap"])


@requires_cli
def test_spinal_profile_override_wins():
    with _store() as store:
        conn = store.connection
        _enable(conn, **{"spinal.override": {
            "cap": 9, "costs": {"trap_bar_deadlift": 5},
        }})
        facts = rust_spinal.read_only_spinal(conn, "2024-10-09")
    assert facts.cap == 9.0
    assert {
        row.base_cost for row in facts.contributions
        if row.exercise_id == "trap_bar_deadlift"
    } == {5.0}


@requires_cli
@pytest.mark.parametrize("overrides", [
    {},
    {"continuity.allow_relax_fixed": True},
    {"continuity.apply": False},
    {"continuity.min_returns_per_band": 50},
])
def test_continuity_matches_flag_off_python(overrides):
    day = "2024-10-13"
    with _store() as store:
        conn = store.connection
        _enable(conn, **overrides)
        effective = settings_profile.feature_settings(conn, day)
        thresholds = effective.thresholds
        expected = continuity_calibration.compute(
            RuleContext.from_store(conn, end=day).sets,
            short_days=thresholds.continuity_short_days,
            medium_days=thresholds.continuity_medium_days,
            long_days=thresholds.continuity_long_days,
            medium_multiplier=thresholds.continuity_medium_multiplier,
            long_multiplier=thresholds.continuity_long_multiplier,
            config=effective.continuity,
        )
        actual = rust_continuity.read_only_continuity(conn, day)
    assert actual.n_total > 0
    assert actual.as_dict() == expected.as_dict()


@requires_cli
def test_continuity_without_history():
    with _store() as store:
        _enable(store.connection)
        report = rust_continuity.read_only_continuity(store.connection, "2023-01-01")
    assert (report.n_total, report.applied) == (0, False)


@requires_cli
def test_flag_on_consumers_do_not_recompute_in_python(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("Python derivation ran flag-on")

    monkeypatch.setattr(registry, "weekly_spinal_costs", fail)
    monkeypatch.setattr(continuity_calibration, "compute", fail)
    with _store() as store:
        conn = store.connection
        _enable(conn)
        response = Handler._continuity(None, conn, "2024-10-13")
        assert response["calibration"]["n_total"] > 0
        session_id = str(conn.execute(
            "SELECT session_id FROM session ORDER BY occurred_on DESC LIMIT 1"
        ).fetchone()[0])
        facts = critique_facts.build_facts(conn, session_id)
        core = rust_spinal.read_only_spinal(conn, "2024-10-13")
    assert (facts.week, facts.week_cost, facts.spine_cap) == (
        core.week, core.cost, core.cap,
    )


@requires_cli
def test_prescription_document_and_narrow_path_agree_before_the_session():
    """`prepare` excludes the session date: read-only as of the day before matches."""
    with _store() as store:
        conn = store.connection
        _enable(conn)
        narrow = rust_spinal.read_only_spinal(conn, "2024-10-08")
        context = RuleContext.from_store(conn, end="2024-10-08")
        rule = load_document().rule("PRG-SPINE-001")
    expected = registry.weekly_spinal_costs(rule, context)["2024-W41"]["cost"]
    assert narrow.cost == pytest.approx(expected)


def _stub_settings(monkeypatch, cli: str) -> None:
    settings = SimpleNamespace(
        rust_enabled=True, rust_cli_path=cli, rust_timeout_seconds=4
    )
    monkeypatch.setattr(
        ResolverSettings, "load", staticmethod(lambda conn, day: settings)
    )


def _script(tmp_path: Path, body: str) -> str:
    path = tmp_path / "resolver-cli"
    path.write_text(f"#!/bin/sh\ncat >/dev/null\n{body}\n")
    path.chmod(0o755)
    return str(path)


@pytest.mark.parametrize("read", [
    rust_spinal.read_only_spinal, rust_continuity.read_only_continuity,
])
@pytest.mark.parametrize("body", [
    "exit 3",
    "echo not-json",
    "echo '" + json.dumps({"schema_version": 1}) + "'",
    "echo '" + json.dumps({"schema_version": rust_export.SCHEMA_VERSION}) + "'",
    None,
])
def test_adapters_fail_closed(monkeypatch, tmp_path, read, body):
    cli = str(tmp_path / "missing") if body is None else _script(tmp_path, body)
    with _store() as store:
        _stub_settings(monkeypatch, cli)
        with pytest.raises(Exception) as caught:
            read(store.connection, "2024-10-09")
    assert not isinstance(caught.value, AssertionError)


@pytest.mark.python_paths
@pytest.mark.parametrize("read", [
    rust_spinal.read_only_spinal, rust_continuity.read_only_continuity,
])
def test_adapters_require_the_flag(read):
    with _store() as store, pytest.raises(RuntimeError, match="requires the Rust"):
        read(store.connection, "2024-10-09")


@pytest.mark.python_paths
def test_continuity_endpoint_stays_python_when_disabled(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("Rust ran flag-off")

    monkeypatch.setattr(rust_read_only, "run", fail)
    thresholds = Thresholds.load()
    with _store() as store:
        conn = store.connection
        response = Handler._continuity(None, conn, "2024-10-13")
        expected = continuity_calibration.compute(
            RuleContext.from_store(conn, end="2024-10-13").sets,
            short_days=thresholds.continuity_short_days,
            medium_days=thresholds.continuity_medium_days,
            long_days=thresholds.continuity_long_days,
            medium_multiplier=thresholds.continuity_medium_multiplier,
            long_multiplier=thresholds.continuity_long_multiplier,
        )
    assert response["calibration"] == expected.as_dict()


@requires_cli
def test_flag_on_workout_summary_uses_core_spinal_facts(monkeypatch):
    from strength_coach import workout

    def fail(*args, **kwargs):
        raise AssertionError("Python derivation ran flag-on")

    day = "2024-10-13"
    with _store() as store:
        conn = store.connection
        started = workout.start(conn, for_date=day, plan=PLAN)
        workout.add_set(
            conn, started["workout_id"], exercise_id="trap_bar_deadlift",
            load_kg=150, reps=5, rir=2,
        )
        ended = workout.end(conn, started["workout_id"], session_rpe=7, duration_min=45)
        _enable(conn)
        core = rust_spinal.read_only_spinal(conn, day)
        monkeypatch.setattr(registry, "weekly_spinal_costs", fail)
        spinal = workout.summary(
            conn, ended["workout_id"], include_ratios=False
        )["special"]["spinal"]
    assert (spinal["week"], spinal["weekly_cost"], spinal["weekly_cap"]) == (
        core.week, core.cost, core.cap,
    )
    assert spinal["weeks"][core.week] == core.weekly_costs()

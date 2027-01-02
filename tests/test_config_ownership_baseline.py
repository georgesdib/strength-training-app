"""Workout baseline for moving configuration into the Rust core (issue #172).

Each case builds a plan from synthetic history with fixed seeds and compares it with the saved
JSON in `tests/fixtures/config_ownership/`. A difference means a workout changed. Regenerate
only where `docs/plans/RUST-CONFIG-OWNERSHIP.md` says workouts change:

    REGENERATE_CONFIG_BASELINE=1 .venv/bin/python -m pytest tests/test_config_ownership_baseline.py
"""

from __future__ import annotations

import builtins
import io
import json
import os
import shutil
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from test_rust_ownership_guard import _add_velocity

from strength_coach import settings_profile
from strength_coach.features.deload import DeloadContext
from strength_coach.prescribe import engine, gather, generator, minimum_session, rust_export
from strength_coach.prescribe.models import Prescription, plan_item_payload
from strength_coach.rules import loader as rules_loader
from strength_coach.store import db, repositories
from strength_coach.utils import config_io, exercises, paths, yaml_files
from strength_coach.web import plan_amendments
from tests.test_rust_corpus import RUST_CLI, build_synthetic_store

FOR_DATE = "2026-09-07"
SEED = 42
FIXTURES = Path(__file__).parent / "fixtures" / "config_ownership"
REGENERATE = os.environ.get("REGENERATE_CONFIG_BASELINE") == "1"
REQUIRE_CLI = os.environ.get("REQUIRE_RUST_CLI") == "1" or os.environ.get("CI") == "true"
requires_cli = pytest.mark.skipif(
    not RUST_CLI.exists() and not REQUIRE_CLI,
    reason="release resolver-cli not built (cargo build --release in rust/)",
)
#: Identity and clock values: they name a run, not a workout.
VOLATILE_KEYS = frozenset({"run_id", "input_hash", "calibration_id", "generated_at", "created_at"})


@pytest.fixture(autouse=True)
def shipped_config_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Read a copy of `config/` without the git-ignored local overlays of this machine."""
    copy = tmp_path / "config"
    shutil.copytree(paths.config_dir(), copy, ignore=shutil.ignore_patterns("*.local.*"))
    monkeypatch.setattr(paths, "config_dir", lambda *parts: copy.joinpath(*parts))


def _store(**settings: Any) -> db.Store:
    store = build_synthetic_store(sessions=36)
    settings_profile.save(
        store.connection,
        set_values={
            "rust_resolver.enabled": True,
            "rust_resolver.cli_path": str(RUST_CLI),
            "rust_resolver.seed_override": SEED,
            **settings,
        },
        effective_from="2000-01-01",
    )
    engine.clear_prescription_cache()
    return store


def _stable(value: Any) -> Any:
    """Drop run identity and timestamps at any depth."""
    if isinstance(value, dict):
        return {key: _stable(item) for key, item in value.items() if key not in VOLATILE_KEYS}
    if isinstance(value, (list, tuple)):
        return [_stable(item) for item in value]
    return value


def _plan(prescription: Prescription) -> dict[str, Any]:
    notes = dict(prescription.notes)
    # The resolver note is the run's diagnostic snapshot (binary path, schema version, search
    # counters, digests), which later PRs reshape. Only the chosen exercise per slot is plan.
    notes["resolver"] = {"assignment": notes["resolver"]["assignment"]}
    return {
        "date": prescription.for_date,
        "session_type": prescription.session_type,
        "fallback_level": prescription.fallback_level,
        "items": [plan_item_payload(item) for item in prescription.items],
        "warnings": list(prescription.warnings),
        "issues": list(prescription.issues),
        "notes": notes,
    }


def _build(session_type: str, settings: dict[str, Any] | None = None, **request: Any) -> dict[str, Any]:
    store = _store(**(settings or {}))
    try:
        return _plan(engine.build_prescription(
            store.connection, for_date=FOR_DATE, session_type=session_type, **request,
        ))
    finally:
        store.close()


def _deload() -> dict[str, Any]:
    store = _store()
    try:
        # Week 6 of the block, so the scheduled deload is due on the build date.
        repositories.append_athlete_profile(
            store.connection, effective_from="2026-08-01", max_session_minutes=180,
            block_start_date="2026-08-03",
        )
        plan = _plan(engine.build_prescription(
            store.connection, for_date=FOR_DATE, session_type="bench_hinge",
            deload_context=DeloadContext(presentation="cli_confirmed"),
        ))
        assert plan["notes"]["deload"]
        return plan
    finally:
        store.close()


def _back_flare() -> dict[str, Any]:
    store = _store()
    try:
        store.connection.execute(
            "INSERT INTO symptom_log (logged_on, timing, region, level, created_at) "
            "VALUES ('2026-09-01', 'pre_session', 'low_back', 2, '2026-09-01T09:00:00Z')"
        )
        store.connection.commit()
        plan = _plan(engine.build_prescription(
            store.connection, for_date=FOR_DATE, session_type="hinge",
        ))
        assert plan["notes"]["back_flare"]
        return plan
    finally:
        store.close()


def _top_set() -> dict[str, Any]:
    plan = _build("bench_squat", {"resolver.top_set.mode": "preferred"})
    assert any(item["set_groups"] for item in plan["items"])
    return plan


def _velocity_targets() -> dict[str, Any]:
    store = _store()
    try:
        _add_velocity(store.connection)
        plan = _plan(engine.build_prescription(
            store.connection, for_date=FOR_DATE, session_type="bench_squat",
        ))
        assert any(item["velocity_target"] and item["vbt"] for item in plan["items"])
        return plan
    finally:
        store.close()


def _add_hinge_work(conn: sqlite3.Connection, *, on: str, sets: int) -> None:
    """One earlier session this week, so the budget has used volume to allocate around."""
    session_id = "budget-week"
    conn.execute(
        "INSERT INTO session (session_id, occurred_on, workout_label, set_count, "
        "working_set_count, exercise_count, main_lifts, session_type, source) "
        "VALUES (?, ?, 'synthetic', ?, ?, 1, '[]', 'hinge', 'workout')",
        (session_id, on, sets, sets),
    )
    for number in range(sets):
        raw_id = conn.execute(
            "INSERT INTO raw_row (table_name, source_row, file_sha256, payload) "
            "VALUES ('training', ?, ?, '{}')",
            (number, f"{session_id}-{number}"),
        ).lastrowid
        conn.execute(
            "INSERT INTO clean_set (raw_id, session_id, occurred_on, exercise_id, "
            "raw_exercise, load_kg, load_basis, reps, reps_unit, rir, rir_source, "
            "velocity_present, is_working_set, flags) VALUES (?, ?, ?, 'rdl', 'rdl', "
            "40, 'external', 8, 'reps', 2, 'logged', 0, 1, '[]')",
            (raw_id, session_id, on),
        )
    conn.commit()


def _volume_budget() -> dict[str, Any]:
    """The Python resolver: the Rust core records the budget flag but does not apply it."""
    store = _store(**{"rust_resolver.enabled": False, "rust_resolver.seed_override": -1})
    try:
        _add_hinge_work(store.connection, on="2026-09-07", sets=8)
        repositories.append_athlete_profile(
            store.connection, effective_from="2026-01-02", max_session_minutes=180,
            volume_budget_enabled=True,
        )
        plan = _plan(engine.build_prescription(
            store.connection, for_date="2026-09-09", session_type="squat", rust_seed=SEED,
        ))
        budget = plan["notes"]["volume_budget"]
        assert budget["enabled"] and budget["changed"]
        assert budget["total_after"] != budget["total_before"]
        return plan
    finally:
        store.close()


def _amendment(substitution_for: str | None) -> dict[str, Any]:
    """One swapped or added exercise, resolved the way a plan amendment does it."""
    store = _store()
    try:
        payload, warnings = plan_amendments._build_replacement_item(
            store.connection,
            for_date=FOR_DATE,
            session_type="bench_squat",
            exercise_id="bench_press",
            sets=3,
            reps_low=3,
            reps_high=5,
            rir_target=2,
            rest_s=180,
            essential=substitution_for is not None,
            order_index=1,
            groups=[],
            substitution_for=substitution_for,
            plan={},
        )
        return {"item": payload, "warnings": warnings}
    finally:
        store.close()


CASES: dict[str, Callable[[], dict[str, Any]]] = {
    "squat": lambda: _build("squat"),
    "hinge": lambda: _build("hinge"),
    "bench_squat": lambda: _build("bench_squat"),
    "bench_hinge": lambda: _build("bench_hinge"),
    "accessory": lambda: _build(
        "squat", minimum_session=True, minimum_accessories_only=True, minimum_target_minutes=30,
    ),
    "deload": _deload,
    "back_flare": _back_flare,
    "top_set": _top_set,
    "swap": lambda: _amendment("ssb_squat"),
    "addition": lambda: _amendment(None),
    "velocity_targets": _velocity_targets,
    "volume_budget": _volume_budget,
}


@requires_cli
@pytest.mark.parametrize("case", CASES)
def test_plan_matches_the_baseline(case: str) -> None:
    actual = json.loads(json.dumps(_stable(CASES[case]()), sort_keys=True))
    fixture = FIXTURES / f"{case}.json"
    if REGENERATE:
        fixture.parent.mkdir(parents=True, exist_ok=True)
        fixture.write_text(json.dumps(actual, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    assert actual == json.loads(fixture.read_text(encoding="utf-8"))


def _forbid_config_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail on any route to a config file, including the parse caches that skip `open`."""

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"config read during a build: {args}")

    for target, name in (
        (config_io, "load_yaml"),
        (config_io, "load_optional_yaml"),
        (config_io, "read_text"),
        (yaml_files, "load_yaml_file"),
        (rules_loader, "load_document"),
        (exercises, "taxonomy"),
        (minimum_session.MinimumSessionConfig, "load"),
    ):
        monkeypatch.setattr(target, name, refuse)

    config_root = str(paths.config_dir())
    real_open = io.open

    def guarded_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if str(file).startswith(config_root):
            refuse(file)
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open)
    monkeypatch.setattr(io, "open", guarded_open)


def test_spinal_rule_reads_no_config_file(monkeypatch: pytest.MonkeyPatch) -> None:
    bundle = gather.load_config_bundle()
    rules_loader._parse_document.cache_clear()
    _forbid_config_reads(monkeypatch)

    rule = generator._spinal_rule(bundle.rule_document)

    assert rule is not None and rule.id == "PRG-SPINE-001"


def test_plan_review_facts_read_no_config_file(monkeypatch: pytest.MonkeyPatch) -> None:
    bundle = gather.load_config_bundle()
    taxonomy = exercises.taxonomy()
    store = build_synthetic_store(sessions=4)
    try:
        _forbid_config_reads(monkeypatch)

        facts = rust_export.build_plan_review_facts(
            store.connection,
            for_date=FOR_DATE,
            items=[{"exercise_id": "bench_press", "sets": 3, "rest_s": 180}],
            config=bundle,
            taxonomy=taxonomy,
        )
    finally:
        store.close()

    assert facts["plan_items"][0]["pattern"] == taxonomy.entities["bench_press"]["pattern"]
    assert facts["set_seconds"] == bundle.minimum_session["set_seconds"]

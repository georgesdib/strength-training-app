"""Flagged Rust prescriber (issue #80 step 2): synthetic data only.

Flag off must be byte-identical to the Python path; flag on runs
export -> Rust CLI -> conversion for all four session
types; every Rust failure fails the prescribe with no Python fallback;
the seed is stored in the snapshot and reused on regeneration.
"""

from __future__ import annotations

import copy
import json
import os
import stat
from pathlib import Path

import pytest
from test_rust_corpus import build_synthetic_store

from strength_coach import settings_profile, settings_registry
from strength_coach.prescribe import build_prescription, rust_prescriber
from strength_coach.prescribe.generated import validate_snapshot
from strength_coach.prescribe.resolver import ResolverBuildError
from strength_coach.store import repositories
from strength_coach.web import plan_requests
from strength_coach.web.server import Handler, prescription_dict

ROOT = Path(__file__).resolve().parents[1]
RUST_CLI = ROOT / "rust" / "target" / "release" / "resolver-cli"
FOR_DATE = "2026-09-07"
SESSION_TYPES = ("squat", "hinge", "bench_squat", "bench_hinge")

REQUIRE_CLI = (
    os.environ.get("REQUIRE_RUST_CLI") == "1" or os.environ.get("CI") == "true"
)
requires_cli = pytest.mark.skipif(
    not RUST_CLI.exists() and not REQUIRE_CLI,
    reason="release resolver-cli not built (cargo build --release in rust/)",
)


def test_rust_cli_present_when_required():
    """CI/REQUIRE_RUST_CLI: missing release binary fails, never skips."""
    if REQUIRE_CLI:
        assert RUST_CLI.exists(), (
            "REQUIRE_RUST_CLI/CI set but rust/target/release/resolver-cli "
            "is missing; build it before pytest "
            "(cargo build --manifest-path rust/Cargo.toml --release "
            "--locked -p resolver-cli)"
        )


@pytest.fixture(scope="module")
def synthetic():
    store = build_synthetic_store(sessions=36)
    yield store
    store.close()


def _save(conn, values):
    settings_profile.save(conn, set_values=values, effective_from="2000-01-01")


def _enable(conn, cli_path, **extra):
    _save(
        conn,
        {
            "rust_resolver.enabled": True,
            "rust_resolver.cli_path": str(cli_path),
            "rust_resolver.seed_override": 42,
            "rust_resolver.timeout_seconds": 30,
            **extra,
        },
    )


def _link(tmp_path: Path) -> Path:
    """Another working path of the core, which a test may take away after saving it."""
    link = tmp_path / "linked-resolver-cli"
    link.symlink_to(RUST_CLI)
    return link


def _no_prescription_call(monkeypatch) -> list:
    """Fail on every core call except the one that resolves the configuration."""
    calls: list = []
    real = rust_prescriber.subprocess.run

    def run(command, *args, **kwargs):
        if "--config-only" in command:
            return real(command, *args, **kwargs)
        calls.append(command)
        raise AssertionError(command)

    monkeypatch.setattr(rust_prescriber.subprocess, "run", run)
    return calls


def _disable(conn):
    _save(conn, {"rust_resolver.enabled": False, "rust_resolver.seed_override": -1})


def _stub(tmp_path: Path, mode: str) -> Path:
    """A stub CLI: resolves settings with the real binary, then misbehaves per mode."""
    script = tmp_path / f"stub-{mode}.py"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, subprocess, sys, time\n"
        f"MODE = {mode!r}\n"
        "data = sys.stdin.read()\n"
        "args = sys.argv[1:]\n"
        "if '--config-only' in args:\n"
        f"    out = subprocess.run([{str(RUST_CLI)!r}, *args], input=data, capture_output=True, text=True)\n"
        "    sys.stdout.write(out.stdout)\n"
        "    sys.exit(out.returncode)\n"
        "if MODE == 'timeout':\n"
        "    time.sleep(10)\n"
        "elif MODE == 'exit':\n"
        "    print(json.dumps({'error': {'code': 'boom', 'message': 'stub failure'}}))\n"
        "    sys.exit(2)\n"
        "elif MODE == 'badjson':\n"
        "    print('not json')\n"
        "else:\n"
        "    real = os.environ['RUST_REAL_CLI']\n"
        "    out = subprocess.run([real, *args], input=data, capture_output=True, text=True)\n"
        "    if args:\n"
        "        sys.stdout.write(out.stdout)\n"
        "        sys.exit(out.returncode)\n"
        "    doc = json.loads(out.stdout)\n"
        "    if MODE == 'infeasible':\n"
        "        doc = {'schema_version': doc['schema_version'], 'status': 'infeasible',\n"
        "               'assignment': [], 'diagnostics': {'continuity': {**doc['diagnostics']['continuity'], 'items': []}, 'accessory_only': doc['diagnostics']['accessory_only'], 'deload_evaluation': doc['diagnostics']['deload_evaluation']},\n"
        "               'infeasibility': {'constraint': 'no_eligible_candidate',\n"
        "                                 'slot_id': 'squat_main',\n"
        "                                 'detail': 'stub infeasible'}}\n"
        "    elif MODE == 'tamper_load':\n"
        "        for entry in doc['assignment']:\n"
        "            if entry.get('load_kg'):\n"
        "                entry['load_kg'] = entry['load_kg'] * 3\n"
        "                break\n"
        "    elif MODE == 'tamper_pool':\n"
        "        doc['assignment'][0]['exercise_id'] = 'not_in_pool_exercise'\n"
        "    elif MODE == 'tamper_time_fit':\n"
        "        doc['diagnostics']['time_fit']['status'] = 'applied'\n"
        "    elif MODE == 'tamper_technique':\n"
        "        doc['diagnostics']['technique'] = {'requested': True}\n"
        "    elif MODE == 'tamper_minimum_removed':\n"
        "        doc['diagnostics']['minimum'] = {'removed_slots': "
        "[{'slot_id': 'nope', 'exercise_id': 'nope'}]}\n"
        "    print(json.dumps(doc))\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


# ---------------------------------------------------------------------------
# Settings / UI surface
# ---------------------------------------------------------------------------


def test_rust_settings_registered_with_defaults_and_bounds(synthetic, tmp_path):
    conn = synthetic.connection
    resolved = settings_profile.resolved_registry()
    assert resolved["rust_resolver.enabled"] is True
    assert resolved["rust_resolver.cli_path"] == "rust/target/release/resolver-cli"
    assert resolved["rust_resolver.timeout_seconds"] == 30
    assert resolved["rust_resolver.seed_override"] == -1
    assert resolved["rust_resolver.node_budget"] == 250000
    for key in (
        "rust_resolver.enabled",
        "rust_resolver.cli_path",
        "rust_resolver.timeout_seconds",
        "rust_resolver.node_budget",
    ):
        assert settings_registry.BY_KEY[key].group == "Rust resolver"
    assert settings_registry.BY_KEY["rust_resolver.seed_override"].group == "Resolver"
    # Round-trip through the profile store.
    link = _link(tmp_path)
    _enable(conn, link, **{"rust_resolver.timeout_seconds": 45})
    resolved = settings_profile.state(conn, FOR_DATE)["resolved"]
    assert resolved["rust_resolver.enabled"] is True
    assert resolved["rust_resolver.cli_path"] == str(link)
    assert resolved["rust_resolver.timeout_seconds"] == 45
    assert resolved["rust_resolver.seed_override"] == 42
    _disable(conn)
    # Bounds are enforced by the registry definitions.
    for key, value in (
        ("rust_resolver.timeout_seconds", 0), ("rust_resolver.seed_override", -2),
        ("rust_resolver.seed_override", 2**53),
    ):
        with pytest.raises(ValueError, match=key):
            _save(conn, {key: value})


def test_seed_resolution_precedence_and_bounds():
    # The UI override wins over a stored regeneration seed.
    assert rust_prescriber.resolve_seed(7, 42) == (42, "override")
    assert rust_prescriber.resolve_seed(7, -1) == (7, "stored")
    assert rust_prescriber.resolve_seed(None, 42) == (42, "override")
    seed, source = rust_prescriber.resolve_seed(None, -1)
    assert source == "entropy"
    assert 0 <= seed <= rust_prescriber.SEED_MAX
    with pytest.raises(ResolverBuildError):
        rust_prescriber.resolve_seed(2**53, -1)
    assert rust_prescriber.seed_from_snapshot({"rust": {"seed": 9}}) == 9
    # Top-level seed (both paths, issue #113 stage 3) wins over legacy.
    assert rust_prescriber.seed_from_snapshot(
        {"seed": 11, "rust": {"seed": 9}}
    ) == 11
    assert rust_prescriber.seed_from_snapshot({"rust": {"seed": "9"}}) is None
    assert rust_prescriber.seed_from_snapshot(None) is None


# ---------------------------------------------------------------------------
# Flag off: byte-identical Python behaviour, no subprocess
# ---------------------------------------------------------------------------


@pytest.mark.python_paths
def test_flag_off_is_byte_identical_and_never_runs_cli(synthetic, monkeypatch, tmp_path):
    conn = synthetic.connection
    _disable(conn)
    calls = _no_prescription_call(monkeypatch)
    first = build_prescription(conn, for_date=FOR_DATE, session_type="bench_squat")
    # Explicitly storing the other rust settings (still disabled) must
    # not change the prescription bytes either. The seed override is
    # excluded: since issue #113 stage 3 it pins the Python resolver's
    # seeded ordering too, so changing it legitimately re-rolls.
    _save(
        conn,
        {
            "rust_resolver.cli_path": str(_link(tmp_path)),
            "rust_resolver.timeout_seconds": 5,
        },
    )
    second = build_prescription(conn, for_date=FOR_DATE, session_type="bench_squat")
    assert calls == []
    assert json.dumps(prescription_dict(first), sort_keys=True, default=str) == json.dumps(
        prescription_dict(second), sort_keys=True, default=str
    )
    assert "rust" not in (first.notes.get("resolver") or {})


# ---------------------------------------------------------------------------
# Flag on: real CLI end-to-end, all four session types
# ---------------------------------------------------------------------------


@requires_cli
@pytest.mark.parametrize("session_type", SESSION_TYPES)
def test_flag_on_real_cli_all_session_types(synthetic, session_type):
    conn = synthetic.connection
    _enable(conn, RUST_CLI)
    prescription = build_prescription(conn, for_date=FOR_DATE, session_type=session_type)
    metadata = prescription.notes["resolver"]
    generated = metadata["generated_session"]
    validate_snapshot(generated)
    assert generated["seed"] == 42
    assert generated["seed_source"] == "override"
    assert generated["rust"]["seed"] == 42
    assert generated["rust"]["seed_source"] == "override"
    assert rust_prescriber.seed_from_snapshot(generated) == 42
    assert metadata["input_hash"]
    assert metadata["template_digest"] and metadata["policy_digest"]
    assert metadata["catalogue_digest"]
    assert prescription.items
    # Assignment order is item order; snapshot slots match assignment.
    assert [slot["exercise_id"] for slot in generated["slots"]] == [
        pair[1] for pair in generated["assignment_order"]
    ]
    assert [pair[0] for pair in generated["assignment_order"]] == [
        slot["id"] for slot in generated["slots"]
    ]
    # Warm-ups ride on essential loaded items; groups sum to item sets.
    for item in prescription.items:
        if item.set_groups:
            assert sum(group.sets for group in item.set_groups) == item.sets
        if item.essential and item.load_kg:
            assert item.warmup
    # Null loads are explicit unknowns, never invented numbers.
    for item in prescription.items:
        if item.load_kg is None:
            assert item.unknown_load_reason
    assert prescription.notes["top_set"]["reason_code"]
    assert prescription.notes["session_time"]


@requires_cli
def test_flag_on_build_runs_no_python_spinal_or_continuity(synthetic, monkeypatch):
    """Issue #153: a flag-on build makes no Python weekly-spinal or
    continuity-calibration calculation. Every Python helper that
    could re-derive either fact is replaced with a bomb; the build
    must still succeed from core facts alone, and the descriptive
    spinal block must be the core's final week."""
    from strength_coach.features import continuity_calibration
    from strength_coach.prescribe import engine, generator
    from strength_coach.rules import registry

    def bomb(name):
        def fail(*args, **kwargs):
            raise AssertionError(f"Python {name} ran on a flag-on build")
        return fail

    monkeypatch.setattr(registry, "weekly_spinal_costs", bomb("weekly_spinal_costs"))
    monkeypatch.setattr(registry, "spinal_exposures", bomb("spinal_exposures"))
    monkeypatch.setitem(
        registry._REGISTRY, registry.WEEKLY_SPINAL_CAP,
        bomb("weekly_spinal_cap predicate"),
    )
    monkeypatch.setattr(engine, "_week_spinal", bomb("_week_spinal"))
    monkeypatch.setattr(engine, "_apply_spinal_trim", bomb("_apply_spinal_trim"))
    monkeypatch.setattr(
        engine, "_apply_continuity_stage", bomb("_apply_continuity_stage")
    )
    monkeypatch.setattr(
        continuity_calibration, "compute", bomb("continuity_calibration.compute")
    )
    monkeypatch.setattr(
        generator, "_weekly_spinal_cost", bomb("generator._weekly_spinal_cost")
    )

    conn = synthetic.connection
    _enable(conn, RUST_CLI)
    prescription = build_prescription(conn, for_date=FOR_DATE, session_type="hinge")

    assert prescription.items
    spinal = prescription.notes["spinal_cap"]
    diagnostics = prescription.notes["resolver"]["generated_session"]["rust"][
        "diagnostics"
    ]
    core_week = diagnostics["spinal_week"]
    assert spinal["week"] == core_week["week"]
    assert spinal["cost"] == core_week["cost"]
    assert spinal["cap"] == core_week["cap"]
    assert spinal["over_cap"] is (core_week["cost"] > core_week["cap"])
    if core_week["cost"] > core_week["cap"]:
        assert any(
            issue.startswith(f"SPINAL_CAP:{core_week['week']}:")
            for issue in prescription.issues
        )
    else:
        assert not any(
            issue.startswith("SPINAL_CAP:") for issue in prescription.issues
        )


@requires_cli
def test_flag_on_top_set_groups_ordered(synthetic):
    conn = synthetic.connection
    _enable(conn, RUST_CLI, **{"resolver.top_set.mode": "preferred",
                              # Seed 1 draws bench_press as main (stage 3).
                              "rust_resolver.seed_override": 1})
    prescription = build_prescription(conn, for_date=FOR_DATE, session_type="bench_hinge")
    note = prescription.notes["top_set"]
    if note["status"] == "applied":
        main = prescription.items[1]
        assert len(main.set_groups) >= 2
        assert main.set_groups[0].load_kg == note["top_set_load_kg"]
        assert main.set_groups[0].load_kg >= main.set_groups[-1].load_kg
        assert main.load_kg == main.set_groups[-1].load_kg
        assert sum(group.sets for group in main.set_groups) == main.sets
    _save(conn, {"resolver.top_set.mode": "off"})


@requires_cli
def test_entropy_seed_stored_and_regeneration_reuses_it(synthetic):
    conn = synthetic.connection
    _enable(conn, RUST_CLI, **{"rust_resolver.seed_override": -1})
    first = build_prescription(conn, for_date=FOR_DATE, session_type="bench_squat")
    generated = first.notes["resolver"]["generated_session"]
    seed = rust_prescriber.seed_from_snapshot(generated)
    assert seed is not None
    assert generated["rust"]["seed_source"] == "entropy"
    # Amendments copy the plan/snapshot: the seed carries over unchanged.
    amended_snapshot = copy.deepcopy(generated)
    assert rust_prescriber.seed_from_snapshot(amended_snapshot) == seed
    # Regeneration with the stored seed reproduces the assignment.
    again = build_prescription(
        conn, for_date=FOR_DATE, session_type="bench_squat", rust_seed=seed
    )
    again_generated = again.notes["resolver"]["generated_session"]
    assert again_generated["assignment"] == generated["assignment"]
    assert again_generated["rust"]["seed_source"] == "stored"
    assert [item.exercise_id for item in again.items] == [
        item.exercise_id for item in first.items
    ]


@requires_cli
def test_preview_uses_rust_when_flag_on(synthetic):
    conn = synthetic.connection
    _enable(conn, RUST_CLI)
    payload = Handler._resolver_preview(
        conn, {"date": FOR_DATE, "session_type": "bench_squat"}
    )
    assert payload["ok"] is True
    assert payload["choices"]
    assert any(
        "Rust resolver" in reason
        for choice in payload["choices"]
        for reason in choice["reasons"]
    )
    assert payload["input_hash"]


# ---------------------------------------------------------------------------
# Failure modes: fail clearly, never fall back to Python
# ---------------------------------------------------------------------------


def test_missing_binary_fails_without_fallback(synthetic, monkeypatch, tmp_path):
    conn = synthetic.connection
    link = _link(tmp_path)
    _enable(conn, link)
    link.unlink()
    from strength_coach.prescribe import resolver as resolver_mod

    monkeypatch.setattr(
        resolver_mod,
        "build_resolved",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("python fallback")),
    )
    with pytest.raises(ResolverBuildError) as excinfo:
        build_prescription(conn, for_date=FOR_DATE, session_type="squat")
    assert excinfo.value.details["rust_failure"] == "cli_missing"
    assert "cargo build --release" in str(excinfo.value)


def test_non_executable_binary_fails(synthetic, tmp_path):
    conn = synthetic.connection
    link = _link(tmp_path)
    _enable(conn, link)
    link.unlink()
    link.write_text("#!/bin/sh\n")
    link.chmod(0o644)
    with pytest.raises(ResolverBuildError) as excinfo:
        build_prescription(conn, for_date=FOR_DATE, session_type="squat")
    assert excinfo.value.details["rust_failure"] == "cli_not_executable"


@pytest.mark.parametrize(
    "mode,failure",
    [
        ("timeout", "cli_timeout"),
        ("exit", "cli_exit"),
        ("badjson", "cli_invalid_json"),
    ],
)
def test_stub_failure_modes_fail(synthetic, tmp_path, mode, failure):
    conn = synthetic.connection
    stub = _stub(tmp_path, mode)
    _enable(conn, stub, **{"rust_resolver.timeout_seconds": 1})
    with pytest.raises(ResolverBuildError) as excinfo:
        build_prescription(conn, for_date=FOR_DATE, session_type="squat")
    assert excinfo.value.details["rust_failure"] == failure


@requires_cli
def test_infeasible_output_fails(synthetic, tmp_path, monkeypatch):
    conn = synthetic.connection
    monkeypatch.setenv("RUST_REAL_CLI", str(RUST_CLI))
    stub = _stub(tmp_path, "infeasible")
    _enable(conn, stub)
    with pytest.raises(ResolverBuildError) as excinfo:
        build_prescription(conn, for_date=FOR_DATE, session_type="bench_squat")
    assert excinfo.value.details["rust_failure"] == "infeasible"


@requires_cli
def test_unsupported_shape_fails_clearly(synthetic):
    conn = synthetic.connection
    _enable(conn, RUST_CLI)
    with pytest.raises(ResolverBuildError) as excinfo:
        build_prescription(
            conn, for_date=FOR_DATE, session_type="squat", apply_selection=True
        )
    assert excinfo.value.details["rust_failure"] == "unsupported"
    # Internal Python builds (explicit template / use_resolver=False)
    # stay Python even with the flag on: amend substitution relies on it.
    prescription = build_prescription(
        conn, for_date=FOR_DATE, session_type="bench_squat", use_resolver=False
    )
    assert prescription.items
    assert "rust" not in (prescription.notes.get("resolver") or {})


def test_env_is_clean():
    # The stub delegation env var must not leak into other tests.
    assert "RUST_REAL_CLI" not in os.environ or RUST_CLI.exists()


def _triggered_lift_and_ceiling(monkeypatch, ceiling):
    """Inject facts at the exporter seam (schema v21, #98 PR 3).

    The core derives the per-lift components from raw history rows
    and adjustment/trigger/factor from them; the test supplies
    bench_press rows scoring e1rm 0.3 / rir 0.3 (a corroborated
    -0.2 adjustment) and the given ceiling.
    """
    from strength_coach.prescribe import rust_export

    real_history = rust_export._history_document

    def history_with_lift_rows(*args, **kwargs):
        document = real_history(*args, **kwargs)

        def row(set_id, date, load):
            return {
                "set_id": set_id, "session_id": f"synthetic-{date}",
                "exercise_id": "bench_press", "date": date,
                "load_kg": load, "load_basis": "external", "reps": 5.0,
                "rir": 1.0, "is_working_set": True, "flags": [],
                "velocity_mps": None,
            }

        # Prior baseline 100 kg, last day 96 kg (e1RM ratio 0.96 ->
        # component 0.3 at tolerance 0.10); mean RIR 1.0 against the
        # 2.0 reference -> component 0.3.
        document["lift_sets"] = [
            row(999_101, "2026-08-25", 100.0),
            row(999_102, "2026-09-01", 96.0),
            row(999_103, "2026-09-01", 96.0),
            row(999_104, "2026-09-01", 96.0),
        ]
        return document

    monkeypatch.setattr(rust_export, "_history_document", history_with_lift_rows)
    # The ceiling is core-derived from raw safety rows (schema
    # v19): inject a synthetic active region indirect-linking
    # bench_press at the given ceiling value.
    real_safety = rust_export._safety_document

    def safety_with_ceiling(*args, **kwargs):
        document = real_safety(*args, **kwargs)
        document["symptom_rows"].append({
            "log_id": 999_001, "region": "synthetic_ceiling",
            "logged_on": "2026-09-06", "recorded_on": "2026-09-06",
            "timing": "pre_session", "level": 1,
            "attributed_session_id": None, "attributed_exercise_id": None,
            "attribution_confidence": None,
        })
        empty = {"patterns": [], "muscles": [], "flags": [], "exercises": []}
        document["injury_regions"].append({
            "region": "synthetic_ceiling", "label": "synthetic ceiling",
            "signal_enabled": True, "deload_enabled": False,
            "attribution_scope_enabled": True, "min_session_load": 4,
            "max_entry_age_days": 14,
            "direct": dict(empty),
            "indirect": {**empty, "exercises": ["bench_press"]},
            "irritants": dict(empty),
        })
        document["load_ceiling"]["indirect"] = ceiling
        return document

    monkeypatch.setattr(rust_export, "_safety_document", safety_with_ceiling)


@requires_cli
def test_per_lift_step_down_and_injury_ceiling_reduce_rust_load(
    synthetic, monkeypatch
):
    """Triggered lift + ceiling: one RIR step absorbed by the top set."""
    from strength_coach.prescribe import engine

    conn = synthetic.connection
    _enable(conn, RUST_CLI, **{"resolver.top_set.mode": "preferred",
                              # Seed 1 draws bench_press as main (stage 3).
                              "rust_resolver.seed_override": 1})
    _triggered_lift_and_ceiling(monkeypatch, 0.6)
    engine.clear_prescription_cache()
    prescription = build_prescription(
        conn, for_date=FOR_DATE, session_type="bench_hinge"
    )
    main = next(i for i in prescription.items if i.exercise_id == "bench_press")
    note = prescription.notes["top_set"]
    assert note["status"] == "applied"
    # Ceiling ladder 0.6 -> 0.95/RIR+1, lift step-down -> 0.90/RIR+1:
    # top RIR capped at the fallback ceiling, back-offs at the
    # raised effective RIR (scheme + continuity + bump).
    assert [group.rir_target for group in main.set_groups] == [2, 4]
    assert main.load_kg == main.set_groups[-1].load_kg < note["top_set_load_kg"]
    # Schema v14: synthetic returns retain fully, so the calibrated
    # long-band factor (1.0) relaxes the fixed 0.90 continuity
    # reduction; load_factor is the reduction factor alone.
    assert prescription.notes["continuity_calibration"]["bands"]["long"][
        "factor"
    ] == pytest.approx(1.0)
    assert main.load_factor == pytest.approx(0.9)
    assert "injury_ceiling:0.60" in main.rationale_refs
    assert "per_lift_adjustment:-0.200" in main.rationale_refs
    assert prescription.notes["per_lift_adjustment"]["bench_press"]["triggered"]
    assert any("injury ceiling applied" in w for w in prescription.warnings)
    # Warm-up ramp ascends towards the top-set load.
    assert main.warmup
    assert main.warmup[-1].load_kg < note["top_set_load_kg"]
    _save(conn, {"resolver.top_set.mode": "off"})


@requires_cli
def test_two_step_reduction_dismantles_top_set(synthetic, monkeypatch):
    from strength_coach.prescribe import engine

    conn = synthetic.connection
    _enable(conn, RUST_CLI, **{"resolver.top_set.mode": "preferred",
                              # Seed 1 draws bench_press as main (stage 3).
                              "rust_resolver.seed_override": 1})
    _triggered_lift_and_ceiling(monkeypatch, 0.5)
    engine.clear_prescription_cache()
    prescription = build_prescription(
        conn, for_date=FOR_DATE, session_type="bench_hinge"
    )
    main = next(i for i in prescription.items if i.exercise_id == "bench_press")
    assert main.set_groups == ()
    assert prescription.notes["top_set"]["status"] == "fallback"
    assert prescription.notes["top_set"]["reason_code"] == "blocked_by_design"
    # Cumulative factor 0.85 (ceiling ladder) with the calibrated
    # continuity factor relaxed to 1.0 (schema v14): above the 20%
    # automatic-stack floor, so no stack raise.
    assert main.load_factor == pytest.approx(0.85)
    assert "automatic_load_cap" not in main.rationale_refs
    _save(conn, {"resolver.top_set.mode": "off"})


@pytest.mark.python_paths
@requires_cli
def test_notes_keys_parity_flag_on_vs_off(synthetic):
    from strength_coach.prescribe import engine

    conn = synthetic.connection
    _disable(conn)
    engine.clear_prescription_cache()
    off = build_prescription(conn, for_date=FOR_DATE, session_type="bench_hinge")
    _enable(conn, RUST_CLI)
    engine.clear_prescription_cache()
    on = build_prescription(conn, for_date=FOR_DATE, session_type="bench_hinge")
    # The volume budget and compensation stage is Python-only, so is its record.
    assert set(off.notes) - set(on.notes) == {"volume_budget", "compensation"}
    assert set(on.notes) - set(off.notes) == {"volume_ledger", "resolver"}
    # Continuity calibration is core-owned (schema v14): the note
    # carries the band rows and amended items, same shape as the
    # Python stage's note plus items.
    continuity_note = on.notes["continuity_calibration"]
    assert set(continuity_note["bands"]) == {"short", "medium", "long"}
    assert isinstance(continuity_note["applied"], bool)
    assert isinstance(continuity_note["items"], list)
    assert continuity_note["note"]
    assert on.notes["volume_panel"]["groups"]
    assert on.notes["recovery_guard"]["status"]
    assert on.notes["drop"] is None
    _disable(conn)


@pytest.mark.python_paths
@requires_cli
@pytest.mark.parametrize("budget_on", [False, True])
def test_flag_on_volume_panel_ignores_the_budget_switch(synthetic, budget_on):
    from strength_coach.prescribe import engine

    conn = synthetic.connection
    repositories.append_athlete_profile(
        conn, effective_from="2024-01-01", volume_budget_enabled=budget_on,
    )
    _enable(conn, RUST_CLI)
    engine.clear_prescription_cache()
    notes = build_prescription(conn, for_date=FOR_DATE, session_type="bench_hinge").notes
    assert notes["volume_panel"]["groups"]
    assert "volume_budget" not in notes and "compensation" not in notes
    _disable(conn)


def _anchor_due_deload(conn):
    """Anchor the block so FOR_DATE is the due scheduled window (week 6)."""
    from strength_coach.store import repositories

    repositories.append_athlete_profile(
        conn, effective_from="2026-08-01", max_session_minutes=180,
        block_start_date="2026-08-03",
    )


def _clear_anchor(conn):
    from strength_coach.store import repositories

    repositories.append_athlete_profile(
        conn, effective_from="2026-08-01", max_session_minutes=180,
    )


@requires_cli
def test_deload_blocks_top_set_and_reduces_once(synthetic):
    from strength_coach.features.deload import DeloadContext
    from strength_coach.prescribe import engine

    conn = synthetic.connection
    _enable(conn, RUST_CLI, **{"resolver.top_set.mode": "preferred",
                              # Seed 1 draws bench_press as main (stage 3).
                              "rust_resolver.seed_override": 1})
    _anchor_due_deload(conn)
    engine.clear_prescription_cache()
    try:
        prescription = build_prescription(
            conn,
            for_date=FOR_DATE,
            session_type="bench_hinge",
            deload_context=DeloadContext(presentation="cli_confirmed"),
        )
    finally:
        _clear_anchor(conn)
    main = next(i for i in prescription.items if i.exercise_id == "bench_press")
    assert prescription.notes["top_set"]["status"] == "fallback"
    assert "deload" in prescription.notes["top_set"]["reason"]
    assert main.set_groups == ()
    assert prescription.notes["deload"]["load_multiplier"] == pytest.approx(0.9)
    # Calibrated continuity relaxes to 1.0 on the synthetic
    # returns (schema v14); the core deload is most-restrictive,
    # never squared on top of other reductions (schema v7).
    assert main.load_factor == pytest.approx(0.9)
    assert "MOD-DELOAD-001" in main.rationale_refs
    _save(conn, {"resolver.top_set.mode": "off"})


@requires_cli
def test_deload_suggestion_is_recorded_without_arithmetic(synthetic):
    """Unconfirmed scheduled deload: derived note/warning, items unchanged."""
    from strength_coach.features.deload import DeloadContext
    from strength_coach.prescribe import engine

    conn = synthetic.connection
    _enable(conn, RUST_CLI, **{"resolver.top_set.mode": "preferred",
                              # Seed 1 draws bench_press as main (stage 3).
                              "rust_resolver.seed_override": 1})
    engine.clear_prescription_cache()
    baseline = build_prescription(
        conn, for_date=FOR_DATE, session_type="bench_hinge"
    )
    _anchor_due_deload(conn)
    engine.clear_prescription_cache()
    try:
        prescription = build_prescription(
            conn,
            for_date=FOR_DATE,
            session_type="bench_hinge",
            deload_context=DeloadContext(presentation="cli_unconfirmed"),
        )
    finally:
        _clear_anchor(conn)
    suggestion_reason = (
        "scheduled deload (block week 6; every 6 weeks). Accepting applies "
        "the full deload -- fewer sets, load x0.90, RIR +1 -- for the rest "
        "of the window."
    )
    assert prescription.notes["deload_suggestion"] == {
        "trigger": "scheduled",
        "reason": suggestion_reason,
        "block_week": 6,
        "applied": False,
    }
    assert prescription.warnings[-1] == (
        f"deload suggested: {suggestion_reason}; "
        "train as planned unless confirmed"
    )
    assert "deload" not in prescription.notes
    assert [(i.exercise_id, i.sets, i.load_kg) for i in prescription.items] == [
        (i.exercise_id, i.sets, i.load_kg) for i in baseline.items
    ]
    _save(conn, {"resolver.top_set.mode": "off"})


@requires_cli
def test_cli_force_regeneration_reuses_stored_seed(tmp_path):
    """Actual regeneration entry point: CLI run, then run --force."""
    from strength_coach import cli

    db_path = tmp_path / "coach.db"
    store = build_synthetic_store(str(db_path), sessions=36)
    conn = store.connection
    _enable(conn, RUST_CLI, **{"rust_resolver.seed_override": -1})
    store.close()
    argv = [
        "--db", str(db_path), "run", "--date", FOR_DATE,
        "--session-type", "bench_hinge", "--deload", "no",
    ]
    assert cli.main(argv) == 0
    assert cli.main([*argv, "--force"]) == 0
    from strength_coach.store import db as store_db

    conn = store_db.Store(str(db_path)).connection
    rows = conn.execute(
        "SELECT generated_session_json FROM prescription "
        "WHERE for_date = ? AND session_type = 'bench_hinge' "
        "ORDER BY created_at, rowid",
        (FOR_DATE,),
    ).fetchall()
    assert len(rows) == 2
    snapshots = [json.loads(row[0]) for row in rows]
    assert snapshots[0]["rust"]["seed_source"] == "entropy"
    assert snapshots[1]["rust"]["seed"] == snapshots[0]["rust"]["seed"]
    assert snapshots[1]["rust"]["seed_source"] == "stored"
    assert snapshots[1]["assignment"] == snapshots[0]["assignment"]
    # The UI override wins over the stored seed on the next rebuild.
    _save(conn, {"rust_resolver.seed_override": 4242})
    conn.close()
    assert cli.main([*argv, "--force"]) == 0
    conn = store_db.Store(str(db_path)).connection
    row = conn.execute(
        "SELECT generated_session_json FROM prescription "
        "WHERE for_date = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (FOR_DATE,),
    ).fetchone()
    snapshot = json.loads(row[0])
    assert snapshot["rust"]["seed"] == 4242
    assert snapshot["rust"]["seed_source"] == "override"
    conn.close()


@requires_cli
@pytest.mark.parametrize("session_type", SESSION_TYPES)
def test_candidate_pools_match_dwell_ordering(synthetic, session_type):
    """#88 metadata: candidate_pools (generated session and metadata)
    are the eligible dwell-ordered pools from diagnostics, not the raw
    input pools; preview rank/alternatives derive only from them; the
    persisted Rust block carries full diagnostics and round-trips."""
    conn = synthetic.connection
    _enable(conn, RUST_CLI)
    try:
        prescription = build_prescription(
            conn, for_date=FOR_DATE, session_type=session_type
        )
    finally:
        _disable(conn)
    metadata = prescription.notes["resolver"]
    generated = metadata["generated_session"]
    dwell = {
        row["slot_id"]: [
            entry["exercise_id"]
            for entry in sorted(row["entries"], key=lambda e: e["rank"])
        ]
        for row in generated["rust"]["diagnostics"]["dwell_ordering"]
        if row["entries"]
    }
    assert generated["candidate_pools"] == dwell
    assert metadata["candidate_pools"] == dwell
    rust = generated["rust"]
    for key in (
        "exclusions", "dwell_ordering", "search_order", "search",
        "limitations", "quality_key",
    ):
        assert key in rust["diagnostics"]
    assert rust["assignment_details"]
    for row in rust["assignment_details"]:
        assert {
            "slot_id", "exercise_id", "modifier_reasons",
            "load_unknown_reason", "adjusted_e1rm_kg", "effective_rir",
        } <= set(row)
    # Snapshot JSON round-trip + validation with full diagnostics.
    round_tripped = json.loads(json.dumps(generated))
    validate_snapshot(round_tripped)
    assert round_tripped["rust"]["diagnostics"] == rust["diagnostics"]
    # Preview: rank/alternatives only from the ordered eligible pool.
    parts = rust_prescriber.preview_parts(prescription)
    for choice in parts["choices"]:
        pool = dwell[choice["slot_id"]]
        assert choice["pool_size"] == len(pool)
        assert choice["rank"] == pool.index(choice["chosen"]) + 1
        assert choice["alternatives"] == [e for e in pool if e != choice["chosen"]]


def _omission_document(candidates, *, unrated_mode="confirm"):
    return {
        "settings": {"eligibility": {"require_can_do": False,
                                     "unrated_mode": unrated_mode}},
        "slots": [{
            "id": "slot_a",
            "permitted_patterns": ["squat"],
            "candidates": candidates,
        }],
    }


def _candidate(**overrides):
    base = {
        "exercise_id": "ex",
        "pattern": "squat",
        "pattern_disabled": False,
        "vetoed": False,
        "injury_excluded": False,
        "suitability": {"can_do": True, "will_do": True, "feels_bad": False},
    }
    base.update(overrides)
    return base


def test_omitted_slot_injury_causal_and_counts():
    document = _omission_document([_candidate(injury_excluded=True)])
    output = {"diagnostics": {
        "dwell_ordering": [{"slot_id": "slot_a", "entries": []}],
        "exclusions": [
            {"slot_id": "slot_a", "exercise_id": "ex",
             "reason": "injury_excluded"},
            {"slot_id": "slot_a", "exercise_id": "other",
             "reason": "dwell_cap"},
        ],
    }}
    rows = rust_prescriber._omitted_slot_rows(document, output, {})
    assert rows == [{
        "slot": "slot_a",
        "cause": "injury",
        "reason": "an active injury link excludes every otherwise eligible candidate",
        "excluded": {"active_injury": 1},
    }]


def test_omitted_slot_injury_not_causal_when_suitability_fails():
    """Injury present but the candidate would still fail suitability:
    the label must not claim injury-modified."""
    document = _omission_document([
        _candidate(
            injury_excluded=True,
            suitability={"can_do": False, "will_do": True, "feels_bad": False},
        )
    ])
    output = {"diagnostics": {
        "dwell_ordering": [],
        "exclusions": [
            {"slot_id": "slot_a", "exercise_id": "ex",
             "reason": "injury_excluded"},
        ],
    }}
    rows = rust_prescriber._omitted_slot_rows(document, output, {})
    assert rows[0]["cause"] == "mixed"
    assert rows[0]["excluded"] == {"active_injury": 1}


def test_omitted_slots_empty_choose_one_alternatives_and_vocab():
    document = {
        "settings": {"eligibility": {"require_can_do": True,
                                     "unrated_mode": "confirm"}},
        "slots": [
            {"id": "alt_a", "permitted_patterns": ["squat"],
             "candidates": [_candidate(suitability=None)]},
            {"id": "alt_b", "permitted_patterns": ["squat"],
             "candidates": [_candidate(
                 suitability={"can_do": True, "will_do": False,
                              "feels_bad": False})]},
            {"id": "chosen", "permitted_patterns": ["squat"],
             "candidates": [_candidate()]},
            {"id": "eligible_alt", "permitted_patterns": ["squat"],
             "candidates": [_candidate()]},
        ],
    }
    output = {"diagnostics": {
        "dwell_ordering": [
            {"slot_id": "eligible_alt",
             "entries": [{"exercise_id": "ex", "rank": 1}]},
        ],
        "exclusions": [
            {"slot_id": "alt_a", "exercise_id": "ex", "reason": "unrated"},
            {"slot_id": "alt_b", "exercise_id": "ex", "reason": "will_do"},
        ],
    }}
    rows = rust_prescriber._omitted_slot_rows(
        document, output, {"chosen": "ex"}
    )
    assert [row["slot"] for row in rows] == ["alt_a", "alt_b"]
    assert rows[0]["excluded"] == {"unrated_pending_confirmation": 1}
    assert rows[0]["cause"] == "suitability"
    assert rows[1]["excluded"] == {"will_do_preference": 1}
    assert rows[1]["cause"] == "preference"


@requires_cli
@pytest.mark.python_paths
def test_undulation_dup_applied_flag_on_week_three():
    """DUP always used (owner, #88): week-3 maximal scheme flag-on.

    Isolated synthetic store; anchor at history start puts FOR_DATE
    (trained-week index, long-gap step-back) in cycle week 3 (main maximal 1-3, accessory accessory 8-12). Flag-off
    parity for notes/warning; essential loads rescale up for fewer
    reps at the same RIR, never via a second modifier pass.
    """
    from strength_coach.prescribe import engine
    from strength_coach.store import repositories

    store = build_synthetic_store(sessions=36)
    try:
        conn = store.connection
        repositories.append_athlete_profile(
            conn,
            effective_from="2026-02-02",
            max_session_minutes=180,
            block_start_date="2026-02-02",
        )
        _disable(conn)
        engine.clear_prescription_cache()
        off = build_prescription(conn, for_date=FOR_DATE, session_type="squat")
        _enable(conn, RUST_CLI)
        engine.clear_prescription_cache()
        on = build_prescription(conn, for_date=FOR_DATE, session_type="squat")

        for prescription in (off, on):
            assert prescription.notes["undulation_week"] == 3
            assert prescription.notes["undulation"] == {
                "main": "maximal",
                "accessory": "accessory",
            }
            assert any("DUP week 3" in w for w in prescription.warnings)
            assert not any(
                "undulation" in w and "not applied" in w
                for w in prescription.warnings
            )
        essential = [i for i in on.items if i.essential]
        assert essential
        # Maximal scheme where applicable; fallback strength otherwise.
        assert all(
            (i.reps_low, i.reps_high) in {(1, 3), (3, 5)} for i in essential
        )
        assert any((i.reps_low, i.reps_high) == (1, 3) for i in essential)
        for item in essential:
            for group in item.set_groups:
                assert (group.reps_low, group.reps_high) == (
                    item.reps_low,
                    item.reps_high,
                )
            if item.warmup and item.load_kg:
                assert item.warmup[-1].load_kg <= item.load_kg
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Forced substitution / addition (issue #88 part B)
# ---------------------------------------------------------------------------


def _replacement(conn, exercise_id, **overrides):
    from strength_coach.prescribe import engine

    shape = {
        "sets": 3,
        "reps_low": 3,
        "reps_high": 5,
        "rir_target": 2,
        "rest_s": 180,
        "essential": True,
        "order_index": 1,
    }
    shape.update(overrides)
    shape.setdefault("plan", {})
    return engine.resolve_replacement(
        conn,
        for_date=FOR_DATE,
        session_type="bench_squat",
        exercise_id=exercise_id,
        **shape,
    )


def test_flag_off_replacement_is_python_and_never_runs_cli(synthetic, monkeypatch, tmp_path):
    conn = synthetic.connection
    _disable(conn)
    calls = _no_prescription_call(monkeypatch)
    first, first_warnings, _ = _replacement(conn, "bench_press")
    _save(
        conn,
        {
            "rust_resolver.cli_path": str(_link(tmp_path)),
            "rust_resolver.seed_override": 123,
        },
    )
    second, second_warnings, _ = _replacement(conn, "bench_press")
    assert calls == []
    assert first == second
    assert first_warnings == second_warnings
    assert "rust_forced_substitution" not in first.rationale_refs


@requires_cli
def test_flag_on_substitution_solves_e1rm_load(synthetic):
    conn = synthetic.connection
    _enable(conn, RUST_CLI)
    item, warnings, _vbt = _replacement(conn, "bench_press", order_index=4)
    assert item.exercise_id == "bench_press"
    assert item.order_index == 4
    assert item.essential is True
    assert item.load_kg is not None and item.load_kg > 0
    assert item.unknown_load_reason is None
    assert item.e1rm_kg is not None and item.e1rm_quality == "ok"
    # Load is the core's Epley solve at reps-low/effective RIR, rounded
    # down to the increment — never above the unrounded solve.
    raw = item.e1rm_kg / (1 + (item.reps_low + item.rir_target) / 30)
    assert item.load_kg <= raw + 1e-9
    assert raw - item.load_kg < item.rounding_increment_kg + 1e-9
    assert item.warmup and item.warmup[-1].load_kg < item.load_kg
    assert item.rationale_refs[0] == "rust_forced_substitution"
    assert "PRG-RIR-001" in item.rationale_refs
    assert not any("needs_load_basis" in w for w in warnings)


@requires_cli
def test_flag_on_addition_accessory_also_solves_e1rm(synthetic):
    """An added loadable accessory solves from e1RM, not double progression."""
    conn = synthetic.connection
    _enable(conn, RUST_CLI)
    # bent_over_row, not dumbbell_row: derived collection membership is
    # alphabetical (issue #113), so dumbbell_row is the fourth accessory_row
    # candidate and the synthetic history only performs the first three per
    # slot, leaving it with no e1RM basis to solve from.
    item, _warnings, _vbt = _replacement(
        conn,
        "bent_over_row",
        sets=2,
        reps_low=8,
        reps_high=12,
        essential=False,
        order_index=9,
    )
    assert item.sets == 2 and item.essential is False
    assert item.load_kg is not None and item.load_kg > 0
    assert item.unknown_load_reason is None
    assert item.warmup == ()  # warm-up ramp is essential-gated
    assert "rust_forced_substitution" in item.rationale_refs


def test_exporter_forced_slot_facts_and_generation_unchanged(synthetic):
    from strength_coach.prescribe import rust_export

    conn = synthetic.connection
    plain = rust_export.build_document(
        conn, for_date=FOR_DATE, session_type="bench_squat", seed=42
    )
    assert not any(slot["id"].startswith("swap-") for slot in plain["slots"])
    # pull_up is in no bench_squat pool: its facts must still resolve.
    assert not any(
        c["exercise_id"] == "pull_up"
        for slot in plain["slots"]
        for c in slot["candidates"]
    )
    document = rust_export.build_document(
        conn,
        for_date=FOR_DATE,
        session_type="bench_squat",
        seed=42,
        forced_slot=rust_export.ForcedSlot(
            exercise_id="pull_up",
            order_index=7,
            sets=3,
            reps_low=6,
            reps_high=10,
            rir_target=2,
            rest_s=120,
            essential=False,
        ),
    )
    assert [s["id"] for s in document["slots"][:-1]] == [
        s["id"] for s in plain["slots"]
    ]
    forced = document["slots"][-1]
    assert forced["id"] == "swap-7"
    assert forced["role"] == "accessory"
    assert forced["previous_choice"] is None
    assert forced["permitted_patterns"] == ["vertical_pull"]
    assert forced["scheme"]["load_source"] == "bodyweight"
    assert len(forced["candidates"]) == 1
    candidate = forced["candidates"][0]
    assert candidate["exercise_id"] == "pull_up"
    assert any(
        row["exercise_id"] == "pull_up"
        for row in document["safety"]["suitability_rows"]
    )
    assert "taxonomy_flags" in candidate
    assert "e1rm_basis" not in candidate
    assert "pull_up" in document["history"]["candidate_days"]
    assert "vetoed" not in candidate
    assert "injury_excluded" not in candidate


@requires_cli
@pytest.mark.parametrize(
    "exercise_id,kind,shape_kwargs",
    [
        ("pull_up", "bodyweight", {"reps_low": 6, "reps_high": 10}),
        ("jump_squats", "power_quality", {}),
        ("medicine_ball_chest_pass", "power_quality", {}),
        ("box_jump", "power_quality", {}),
        ("carry", "time_based", {"reps_low": 30, "reps_high": 45}),
        ("plank", "time_based", {"reps_low": 30, "reps_high": 60}),
        ("belt_squat", "latest_or_unknown", {}),
        ("ab_wheel", "bodyweight", {"reps_low": 8, "reps_high": 12}),
    ],
)
def test_flag_on_broader_forced_shapes_resolve_via_core(
    synthetic, exercise_id, kind, shape_kwargs
):
    """Schema v15 (issue #105): broader forced shapes resolve.

    Bodyweight, power/quality-stop, time-based, not-loadable and
    no-e1RM-basis picks reach the core as typed load facts; the
    core validates them and decides the load (zero, unknown with
    a typed reason, or the latest working load) — no adapter
    solve bypasses it and no load is invented.
    """
    conn = synthetic.connection
    _enable(conn, RUST_CLI)
    item, _warnings, _ = _replacement(
        conn, exercise_id, essential=False, **shape_kwargs
    )
    assert item.exercise_id == exercise_id
    assert "rust_forced_substitution" in item.rationale_refs
    if kind == "bodyweight":
        assert item.load_kg == 0.0
        assert item.load_basis == "bodyweight_total"
    elif kind == "power_quality":
        assert item.effort_model == "quality"
        assert item.rir_target is None
        assert item.quality_stop
        assert item.load_kg in (0.0, None)
        if item.load_kg is None:
            assert "power_quality_stop_no_load_target" in (
                item.unknown_load_reason or ""
            )
    elif kind == "time_based":
        assert item.reps_unit == "seconds"
        if item.load_kg is None:
            assert "no_working_history" in (item.unknown_load_reason or "")
    else:  # latest-load reuse or explicit unknown, never invented
        if item.load_kg is None:
            assert "no_e1rm_basis" in (item.unknown_load_reason or "")


def test_flag_off_broader_shapes_unchanged(synthetic):
    """Flag off, bodyweight/power picks resolve through Python as before."""
    conn = synthetic.connection
    _disable(conn)
    bodyweight, _warnings, _ = _replacement(
        conn, "pull_up", reps_low=6, reps_high=10, essential=False
    )
    assert bodyweight.load_kg == 0.0
    assert bodyweight.load_basis == "bodyweight_total"
    power, _warnings, _ = _replacement(
        conn, "box_jump", rir_target=None, essential=False
    )
    assert power.effort_model == "quality"
    assert power.load_kg == 0.0


def test_item_builder_quality_stop_is_yaml_supplied():
    """The power branch reads the supplied YAML wording.

    Scheme quality_stop normally arrives from the exporter (registry
    YAML); when it is absent the builder falls back to the caller-
    supplied registry wording, never a compiled-in string.
    """
    slot = {
        "id": "swap-1",
        "essential": False,
        "scheme": {
            "sets": 3,
            "reps_low": 3,
            "reps_high": 5,
            "rir_low": None,
            "rest_seconds": 120,
            "load_source": "bodyweight",
            "power": True,
            "quality_stop": None,
        },
        "candidates": [
            {
                "exercise_id": "box_jump",
                "power_work": True,
                "e1rm_basis": None,
                "load_increment_kg": 2.5,
                "time_based": False,
                "load_fact": {
                    "kind": "power_quality",
                    "base_load_kg": 0.0,
                    "prior_load_kg": None,
                    "decision": None,
                    "evidence_ref": None,
                    "unknown_reason": None,
                },
            }
        ],
    }
    build = rust_prescriber.facts_item_builder(
        {},
        quality_stop_default="Mutated YAML stop wording",
    )
    item, warnings = build(slot, "box_jump", 1)
    assert item.effort_model == "quality"
    assert item.quality_stop == "Mutated YAML stop wording"
    assert any("Mutated YAML stop wording" in w for w in warnings)


def test_forced_refusal_maps_core_typed_reasons():
    slot = {
        "id": "swap-1",
        "permitted_patterns": ["squat"],
        "scheme": {
            "power": False,
            "load_source": "e1rm",
            "quality_stop": None,
        },
    }
    base = {
        "exercise_id": "ex",
        "pattern": "squat",
        "pattern_disabled": False,
        "vetoed": False,
        "veto_reason": None,
        "injury_excluded": False,
        "suitability": {"can_do": True, "will_do": True, "feels_bad": False},
        "loadable": True,
        "time_based": False,
        "bodyweight": False,
        "e1rm_basis": {"kg": 100.0, "quality": "ok", "age_days": 1},
        "spinal_cost": 0.0,
        "load_increment_kg": 2.5,
        "top_set_would_apply": None,
        "load_fact": {
            "kind": "e1rm",
            "base_load_kg": None,
            "prior_load_kg": None,
            "decision": None,
            "evidence_ref": None,
            "unknown_reason": None,
        },
    }
    # No adapter pre-validation (issue #98 PR 2): the core runs
    # first and its typed exclusion maps to the athlete-actionable
    # refusal. Cannot-do is its own reason, never a constraint veto.
    for reason in (
        "pattern_disabled", "pattern_not_permitted", "constraint_veto",
        "injury_excluded", "unrated", "cannot_do", "will_do", "feels_bad",
    ):
        output = {"diagnostics": {"exclusions": [{
            "slot_id": "swap-1", "exercise_id": "ex",
            "reason": reason, "detail": "core detail",
        }]}}
        refusal = rust_prescriber._forced_refusal(output, "swap-1", "ex", base)
        assert refusal is not None
        assert refusal.details["rust_failure"] == "forced_ineligible"
        assert refusal.details["reason"] == reason
        assert "cannot substitute ex" in str(refusal)
        assert "core detail" in str(refusal)
    # Eligible but unplaced with unknown spinal cost: typed refusal.
    refusal = rust_prescriber._forced_refusal(
        {"diagnostics": {"exclusions": []}}, "swap-1", "ex",
        {**base, "spinal_cost": None},
    )
    assert refusal is not None
    assert refusal.details["reason"] == "spinal_cost_unknown"
    # Eligible and placeable: no refusal.
    assert rust_prescriber._forced_refusal(
        {"diagnostics": {"exclusions": []}}, "swap-1", "ex", base
    ) is None

    def fact(**overrides):
        return {**base["load_fact"], **overrides}

    # Every supported shape passes with a consistent fact.
    supported = [
        (slot, base),
        (
            {**slot, "scheme": {**slot["scheme"], "load_source": "bodyweight"}},
            {
                **base,
                "bodyweight": True,
                "e1rm_basis": None,
                "load_fact": fact(kind="bodyweight", base_load_kg=0.0),
            },
        ),
        (
            {
                **slot,
                "scheme": {
                    **slot["scheme"],
                    "power": True,
                    "quality_stop": "stop when quality drops",
                },
            },
            {
                **base,
                "e1rm_basis": None,
                "load_fact": fact(
                    kind="power_quality",
                    unknown_reason="power_quality_stop_no_load_target",
                ),
            },
        ),
        (
            {
                **slot,
                "scheme": {**slot["scheme"], "load_source": "double_progression"},
            },
            {
                **base,
                "load_fact": fact(
                    kind="double_progression",
                    base_load_kg=50.0,
                    prior_load_kg=47.5,
                    decision="add_increment",
                    evidence_ref="set:2026-09-01/1",
                ),
            },
        ),
        (
            slot,
            {
                **base,
                "time_based": True,
                "load_fact": fact(
                    kind="time_based",
                    base_load_kg=40.0,
                    prior_load_kg=40.0,
                    evidence_ref="set:2026-09-01/2",
                ),
            },
        ),
        (
            slot,
            {
                **base,
                "loadable": False,
                "load_fact": fact(
                    kind="not_loadable",
                    base_load_kg=20.0,
                    prior_load_kg=20.0,
                    evidence_ref="set:2026-09-01/3",
                ),
            },
        ),
        (
            slot,
            {
                **base,
                "e1rm_basis": None,
                "load_fact": fact(
                    kind="latest_load",
                    base_load_kg=80.0,
                    prior_load_kg=80.0,
                    evidence_ref="set:2026-09-01/4",
                ),
            },
        ),
        (
            slot,
            {
                **base,
                "e1rm_basis": None,
                "load_fact": fact(
                    kind="unknown", unknown_reason="no_e1rm_basis"
                ),
            },
        ),
    ]
    from strength_coach.prescribe import rust_validity

    for supported_slot, candidate in supported:
        assert rust_validity.load_fact_error(supported_slot, candidate) is None

    # Inconsistent facts refuse clearly, naming the shape.
    invalid = [
        # e1RM fact without a basis.
        {**base, "e1rm_basis": None},
        # Double-progression base disagrees with its evidence.
        {
            **base,
            "load_fact": fact(
                kind="double_progression",
                base_load_kg=99.0,
                prior_load_kg=47.5,
                decision="add_increment",
                evidence_ref="set:2026-09-01/1",
            ),
        },
        # Prior load without provenance.
        {
            **base,
            "e1rm_basis": None,
            "load_fact": fact(
                kind="latest_load", base_load_kg=80.0, prior_load_kg=80.0
            ),
        },
        # Bodyweight fact on a non-bodyweight exercise.
        {**base, "load_fact": fact(kind="bodyweight", base_load_kg=0.0)},
    ]
    for candidate in invalid:
        assert rust_validity.load_fact_error(slot, candidate) is not None
    # The core refusal maps to the invalid-fact error shape.
    error = rust_prescriber._forced_invalid_fact("ex", "e1rm", "core detail")
    assert error.details["rust_failure"] == "forced_invalid_load_fact"
    assert error.details["reason"] == "invalid_load_fact"
    assert "invalid load fact" in str(error)
    assert "disable the Rust resolver" in str(error)


@requires_cli
def test_flag_on_veto_refuses_via_core_without_fallback(monkeypatch):
    from strength_coach.prescribe import engine
    from strength_coach.store import repositories
    from strength_coach.web import plan_amendments

    store = build_synthetic_store(sessions=36)
    try:
        conn = store.connection
        repositories.append_athlete_constraint(
            conn,
            kind="contraindication",
            region="shoulder",
            severity="hard_exclude",
            forbidden_exercises=["bench_press"],
        )
        conn.commit()
        _enable(conn, RUST_CLI)
        # The core runs first and returns the typed veto reason
        # (issue #98 PR 2); no adapter pre-validation, no fallback.
        monkeypatch.setattr(
            engine,
            "build_item",
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("python fallback")
            ),
        )
        with pytest.raises(ResolverBuildError) as excinfo:
            _replacement(conn, "bench_press")
        assert excinfo.value.details["reason"] == "constraint_veto"
        # The amend surface converts the refusal, still no fallback.
        with pytest.raises(plan_amendments.PlanAmendmentError) as amend_exc:
            plan_amendments._build_replacement_item(
                conn,
                for_date=FOR_DATE,
                session_type="bench_squat",
                exercise_id="bench_press",
                sets=3,
                reps_low=3,
                reps_high=5,
                rir_target=2,
                rest_s=180,
                essential=True,
                order_index=1,
                groups=[],
                substitution_for="ssb_squat", plan={},
            )
        assert amend_exc.value.code == "rust_substitution_failed"
        assert "cannot substitute bench_press" in amend_exc.value.message
    finally:
        store.close()


@requires_cli
def test_flag_on_injury_and_suitability_refuse_without_fallback(monkeypatch):
    from strength_coach.prescribe import engine
    from strength_coach.store import repositories

    store = build_synthetic_store(sessions=36)
    try:
        conn = store.connection
        _enable(conn, RUST_CLI)
        monkeypatch.setattr(
            engine,
            "build_item",
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("python fallback")
            ),
        )
        for exercise_id, rating, reason in (
            # Cannot-do is its own typed reason (issue #98 PR 2),
            # never folded into the constraint veto.
            ("dumbbell_row", {"can_do": False}, "cannot_do"),
            ("kettlebell_swing", {"will_do": False}, "will_do"),
            ("leg_extension", {"feels_bad": True}, "feels_bad"),
        ):
            repositories.append_exercise_suitability(
                conn,
                exercise_id=exercise_id,
                rated_on="2026-09-01",
                **rating,
            )
            conn.commit()
            with pytest.raises(ResolverBuildError) as excinfo:
                _replacement(conn, exercise_id, essential=False)
            assert excinfo.value.details["reason"] == reason, exercise_id

        # Active shoulder injury known as of the date excludes bench.
        conn.execute(
            "INSERT INTO symptom_log (logged_on, timing, region, level, created_at) "
            "VALUES ('2026-09-01', 'pre_session', 'shoulder', 2, "
            "'2026-09-01T09:00:00Z')"
        )
        conn.commit()
        with pytest.raises(ResolverBuildError) as excinfo:
            _replacement(conn, "bench_press")
        assert excinfo.value.details["reason"] == "injury_excluded"
    finally:
        store.close()


def test_flag_on_cli_failure_refuses_without_fallback(synthetic, monkeypatch, tmp_path):
    from strength_coach.prescribe import engine

    conn = synthetic.connection
    link = _link(tmp_path)
    _enable(conn, link)
    link.unlink()
    monkeypatch.setattr(
        engine,
        "build_item",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("python fallback")),
    )
    with pytest.raises(ResolverBuildError) as excinfo:
        _replacement(conn, "bench_press")
    assert excinfo.value.details["rust_failure"] == "cli_missing"


@requires_cli
def test_forced_seed_stored_reuse_and_override_wins(synthetic, monkeypatch):
    conn = synthetic.connection
    documents = []
    real_run = rust_prescriber.run_rust_cli

    def spy(cli_path, timeout, document):
        documents.append(document)
        return real_run(cli_path, timeout, document)

    monkeypatch.setattr(rust_prescriber, "run_rust_cli", spy)
    monkeypatch.setattr(
        rust_prescriber, "stored_seed_for", lambda conn, **k: 777
    )
    # Stored plan seed is reused when no override is pinned.
    _enable(conn, RUST_CLI, **{"rust_resolver.seed_override": -1})
    _replacement(conn, "bench_press")
    assert documents[-1]["settings"]["dwell"]["seed"] == 777
    # The document sent to the CLI is pruned to the forced slot only,
    # with session constraints neutralised and top-set intent off.
    document = documents[-1]
    assert [slot["id"] for slot in document["slots"]] == ["swap-1"]
    assert document["choose_one_groups"] == []
    assert document["constraints"]["required_patterns"] == []
    assert "spent" not in document["constraints"]["spinal"]
    assert document["constraints"]["spinal"]["cap"] == 1_000_000.0
    assert document["constraints"]["volume"]["tolerance"] == 1_000_000.0
    assert document["constraints"]["top_set"]["intent"] == "off"
    # The UI override wins over the stored seed.
    _enable(conn, RUST_CLI, **{"rust_resolver.seed_override": 42})
    _replacement(conn, "bench_press")
    assert documents[-1]["settings"]["dwell"]["seed"] == 42


@requires_cli
def test_flag_on_back_flare_core_floor_no_double_apply():
    store = build_synthetic_store(sessions=36)
    try:
        conn = store.connection
        _enable(conn, RUST_CLI)
        calm, _w, _v = _replacement(conn, "bench_press")
        conn.execute(
            "INSERT INTO symptom_log (logged_on, timing, region, level, created_at) "
            "VALUES ('2026-09-01', 'pre_session', 'low_back', 2, "
            "'2026-09-01T09:00:00Z')"
        )
        conn.commit()
        flared, _w, _v = _replacement(conn, "bench_press")
        # Core modifier + core back-flare hold floor RIR and scale
        # the load once; no Python effort-hold stage runs flag-on.
        assert flared.rir_target == max(calm.rir_target, 3)
        assert flared.load_kg is not None and calm.load_kg is not None
        assert flared.load_kg < calm.load_kg
        # Direct-erector work under an active flare is injury-excluded
        # in the candidate facts, so a forced pick refuses explicitly
        # rather than dose-capping its way in (the core dose binds
        # only for a loadable pick that is not injury-excluded).
        with pytest.raises(ResolverBuildError) as excinfo:
            _replacement(
                conn,
                "back_extension",
                sets=5,
                reps_low=10,
                reps_high=12,
                essential=False,
            )
        assert excinfo.value.details["reason"] == "injury_excluded"
    finally:
        store.close()


@requires_cli
def test_amend_payload_carries_rust_provenance_and_groups(synthetic):
    from strength_coach.web import plan_amendments

    conn = synthetic.connection
    _enable(conn, RUST_CLI)
    payload, warnings = plan_amendments._build_replacement_item(
        conn,
        for_date=FOR_DATE,
        session_type="bench_squat",
        exercise_id="bench_press",
        sets=3,
        reps_low=3,
        reps_high=5,
        rir_target=2,
        rest_s=180,
        essential=True,
        order_index=1,
        plan={},
        groups=[
            {"sets": 1, "load_kg": 110.0, "reps_low": 3, "reps_high": 5,
             "rir_target": 1},
            {"sets": 2, "load_kg": 95.0, "reps_low": 3, "reps_high": 5,
             "rir_target": 2},
        ],
        substitution_for="ssb_squat",
    )
    assert payload["exercise_id"] == "bench_press"
    assert payload["substitution_for"] == "ssb_squat"
    assert "rust_forced_substitution" in payload["refs"]
    assert payload["load_kg"] is not None
    assert sum(group["sets"] for group in payload["set_groups"]) == 3
    assert isinstance(warnings, list)


@requires_cli
def test_model_suggested_substitution_acceptance_resolves_via_rust(monkeypatch):
    """Model-assisted substitution folds into the same amend path.

    The suggestion layer is proposal-only (operations, never loads);
    preview and acceptance both funnel through
    `_prepare_amendment` -> `_build_replacement_item` ->
    `engine.resolve_replacement`, so flag-on the accepted candidate
    is load-resolved by the Rust forced slot.
    """
    from strength_coach.intelligence.model import plan_suggestion
    from strength_coach.store import ios_devices, ios_workflow
    from strength_coach.web import plan_amendments

    store = build_synthetic_store(sessions=36)
    try:
        conn = store.connection
        code = ios_devices.mint_pairing_code(conn)["code"]
        ios_devices.pair(conn, code=code, label="iPhone")
        conn.commit()
        _enable(conn, RUST_CLI)
        plan = {
            "for_date": FOR_DATE,
            "session_type": "bench_squat",
            "items": [
                {
                    "order_index": 1,
                    "exercise_id": "ssb_squat",
                    "sets": 3,
                    "reps_low": 3,
                    "reps_high": 5,
                    "reps_unit": "reps",
                    "load_kg": 100.0,
                    "load_basis": "external",
                    "rir_target": 2,
                    "rest_s": 180,
                    "essential": True,
                    "rounding_increment_kg": 0.5,
                    "set_groups": [],
                    "warmup": [],
                    "unknown_load_reason": None,
                }
            ],
            "warnings": [],
            "notes": {},
        }
        issued = plan_amendments.publish_web_plan(
            conn, plan, requested_session_type="bench_squat"
        )
        assert issued is not None
        # The synthetic plan date is in the past for the real clock;
        # pin the amendment clock to the plan date.
        monkeypatch.setattr(
            ios_workflow, "now_iso", lambda: "2026-09-07T08:00:00+00:00"
        )
        # A model reply: operations only, no load anywhere. The
        # suggested shape is bodyweight (schema v15): it must take
        # the same typed-load-fact path as a manual substitution.
        parsed = plan_suggestion.parse(json.dumps({
            "reply": "Swap the squat for pull-ups today.",
            "operations": [
                {"op": "substitute", "plan_item_index": 1,
                 "exercise_id": "pull_up"}
            ],
        }))
        operations = parsed["operations"]
        assert all("load_kg" not in op for op in operations)

        # Preview (what the athlete sees before accepting) already
        # carries the Rust-resolved load and provenance.
        proposal = plan_amendments.preview_amendment(
            conn, issued_plan_id=issued["issued_plan_id"], operations=operations
        )
        preview_item = proposal["plan"]["items"][0]
        assert preview_item["exercise_id"] == "pull_up"
        assert preview_item["substitution_for"] == "ssb_squat"
        assert preview_item["load_kg"] == 0.0
        assert "rust_forced_substitution" in preview_item["refs"]

        # Acceptance re-runs the same amendment path and issues a
        # replacement plan with the Rust-resolved item.
        accepted = plan_amendments.amend_plan(
            conn,
            {"issued_plan_id": issued["issued_plan_id"], "items": operations},
        )
        assert accepted["issued_plan_id"] != issued["issued_plan_id"]
        row = conn.execute(
            "SELECT plan_json FROM ios_issued_plan WHERE issued_plan_id = ?",
            (accepted["issued_plan_id"],),
        ).fetchone()
        accepted_item = json.loads(row[0])["items"][0]
        assert accepted_item["exercise_id"] == "pull_up"
        assert accepted_item["load_kg"] == preview_item["load_kg"]
        assert "rust_forced_substitution" in accepted_item["refs"]
    finally:
        store.close()


def test_convert_programme_notes_final_shape_and_snapshot() -> None:
    """#96: conversion notes come from core diagnostics; the item
    builder and snapshot see final DUP reps / under-MEV sets."""
    from strength_coach.prescribe.models import PrescriptionItem

    document = json.loads(
        (ROOT / "rust" / "fixtures" / "session-input.json").read_text()
    )
    output = json.loads(
        (ROOT / "rust" / "fixtures" / "session-output-resolved.json").read_text()
    )
    seen: dict[str, tuple[int, int, int]] = {}

    def builder(slot, exercise_id, order_index):
        scheme = slot["scheme"]
        seen[slot["id"]] = (
            scheme["sets"], scheme["reps_low"], scheme["reps_high"]
        )
        return (
            PrescriptionItem(
                order_index=order_index,
                exercise_id=exercise_id,
                sets=scheme["sets"],
                reps_low=scheme["reps_low"],
                reps_high=scheme["reps_high"],
                load_kg=None,
                load_basis="synthetic",
                rounding_increment_kg=2.5,
                rir_target=scheme.get("rir_target"),
                rest_s=scheme.get("rest_seconds"),
                essential=bool(slot.get("essential")),
            ),
            [],
        )

    converted = rust_prescriber.convert(
        document, output, item_builder=builder, require_can_do=False
    )
    assert converted.undulation_week == 3
    assert converted.undulation_note == {
        "main": "maximal", "accessory": "accessory"
    }
    assert converted.under_mev_note == {
        "applied": True,
        "changes": ["horizontal_pull:synthetic_dumbbell_row+1"],
        "exercise_ids": ["synthetic_dumbbell_row"],
        "injury_blocked": [],
    }
    assert any(
        warning.startswith("DUP week 3: main maximal, accessory accessory")
        for warning in converted.warnings
    )
    assert any(
        warning.startswith("MOD-VOL-002: under-MEV accessory progression:")
        for warning in converted.warnings
    )
    # #96 PR B: back-flare/stack/trim notes from core diagnostics.
    assert converted.back_flare_note == {}
    assert converted.back_flare_warning is None
    assert converted.load_stack_warning is None
    assert converted.exposure_note == {"enabled": False, "applied": False}
    assert converted.volume_note == {
        "applied": False, "reductions": {}, "warning_count": 0
    }
    assert converted.spinal_note["applied"] is False
    assert converted.spinal_note["week"] == "2027-W01"
    assert "removed_slots" not in converted.spinal_note
    # Builder saw final shapes: maximal mains, under-MEV row at 4 sets.
    assert seen["squat_main"] == (3, 1, 3)
    assert seen["accessory_row"] == (4, 8, 12)
    assert seen["power"] == (3, 3, 5)
    by_exercise = {item.exercise_id: item for item in converted.items}
    row = by_exercise["synthetic_dumbbell_row"]
    assert row.sets == 4
    assert "MOD-VOL-002" in row.rationale_refs
    assert (by_exercise["synthetic_ssb_squat"].reps_low,
            by_exercise["synthetic_ssb_squat"].reps_high) == (1, 3)

    snapshot, _metadata = rust_prescriber.snapshot_and_metadata(
        document=document,
        converted=converted,
        for_date="2026-11-02",
        session_type="squat",
        seed=42,
        seed_source="synthetic",
        template_digest="synthetic",
        policy_digest="synthetic",
        catalogue_digest="synthetic",
        cli_path="synthetic",
    )
    slots = {slot["id"]: slot for slot in snapshot["slots"]}
    assert slots["squat_main"]["reps_low"] == 1
    assert slots["squat_main"]["reps_high"] == 3
    assert slots["accessory_row"]["sets"] == 4
    assert snapshot["rust"]["diagnostics"]["undulation"]["cycle_week"] == 3
    assert snapshot["rust"]["diagnostics"]["under_mev"]["applied"] is True
    assert snapshot["rust"]["diagnostics"]["back_flare"] is None
    assert snapshot["rust"]["diagnostics"]["load_stack"] == {
        "floor": 0.8, "capped": []
    }
    assert snapshot["rust"]["diagnostics"]["trims"]["spinal"]["week"] == (
        "2027-W01"
    )


def test_forced_prune_neutralises_programme_facts() -> None:
    """#96: a forced amend shape never grows DUP or an under-MEV set."""
    document = json.loads(
        (ROOT / "rust" / "fixtures" / "session-input.json").read_text()
    )
    pruned = rust_prescriber._prune_to_forced_slot(
        copy.deepcopy(document), "squat_main"
    )
    assert [slot["id"] for slot in pruned["slots"]] == ["squat_main"]
    assert pruned["slots"][0]["allow_top_set"] is False
    assert "dup" not in pruned["slots"][0]
    assert pruned["undulation"]["enabled"] is False
    assert pruned["under_mev"]["enabled"] is False
    assert "groups" not in pruned["under_mev"]
    # #96 PR B: trims neutralised, back-flare/stack facts kept.
    assert pruned["trims"]["exposure"]["enabled"] is False
    assert pruned["trims"]["mrv"]["enabled"] is False
    assert "prior_cost" not in pruned["trims"]["spinal"]
    assert pruned["trims"]["spinal"]["cap"] == 1_000_000
    assert pruned["trims"]["mrv"]["groups"] == document["trims"]["mrv"]["groups"]
    # Safety rows stay (eligibility/back-flare see real state);
    # only the ceiling policy is neutralised (schema v19).
    assert pruned["safety"]["symptom_rows"] == document["safety"]["symptom_rows"]
    assert pruned["safety"]["load_ceiling"]["direct"] == 1.0
    assert pruned["safety"]["load_ceiling"]["indirect"] == 1.0


@requires_cli
def test_flag_on_technique_minimum_time_fit_core_owned(synthetic):
    """#96 PR C: technique/minimum/time fit run in the core flag-on.

    Notes/warnings keep the Python shape; no Python reducer runs
    (the core outcomes are what conversion surfaces).
    """
    conn = synthetic.connection
    _enable(conn, RUST_CLI)
    prescription = build_prescription(
        conn,
        for_date=FOR_DATE,
        session_type="squat",
        technique_throttle=True,
        minimum_session=True,
        minimum_target_minutes=30,
        minimum_include_main=True,
    )
    notes = prescription.notes
    technique = notes["technique_throttle"]
    assert technique["requested"] is True
    assert technique["load_multiplier"] == pytest.approx(0.90)
    assert technique["rir_floor"] == 3
    minimum = notes["minimum_session"]
    assert minimum["requested"] is True
    assert minimum["target_minutes"] == 30
    assert minimum["include_main"] is True
    assert minimum["status"] in {"applied", "partial", "already_short",
                                  "unavailable"}
    time_fit = notes["time_fit"]
    assert time_fit["target_source"] == "athlete_profile.max_session_minutes"
    assert time_fit["status"] in {"applied", "partial", "already_within"}
    warnings = prescription.warnings
    assert any("MOD-TECH-001" in warning for warning in warnings)
    assert any("MOD-MIN-001" in warning for warning in warnings)
    # Technique scope is the main lift by default: essential RIR
    # is floored at 3 (cap 4) unless the item is power/no-RIR.
    for item in prescription.items:
        if item.essential and item.rir_target is not None:
            assert 3 <= item.rir_target <= 4


def test_forced_prune_neutralises_session_fit() -> None:
    """#96 PR C: a forced amend shape never grows technique/
    minimum/time trimming; YAML constants stay in the document."""
    document = json.loads(
        (ROOT / "rust" / "fixtures" / "session-input.json").read_text()
    )
    document["session_fit"]["technique"]["requested"] = True
    document["session_fit"]["minimum"] = {
        "requested": True, "target_minutes": 30, "include_main": True,
    }
    pruned = rust_prescriber._prune_to_forced_slot(
        copy.deepcopy(document), "squat_main"
    )
    fit = pruned["session_fit"]
    assert fit["technique"]["requested"] is False
    assert fit["technique"]["patterns"] is None
    assert fit["minimum"]["requested"] is False
    assert fit["time_fit"]["enabled"] is False
    assert fit["config"]["targets_minutes"] == [30, 45, 60]
    assert "prior_mix" not in pruned["trims"]["spinal"]


@requires_cli
def test_flag_on_accessory_only_rescue_when_main_pool_empty():
    """Issue #105: no eligible main lift rescues, never fails/hybrid.

    Every squat-main candidate is vetoed; the core omits the
    essential slots, fills accessories within caps, and the note,
    warning, snapshot diagnostics and preview all state the
    accessory-only fallback explicitly.
    """
    from strength_coach.prescribe import rust_export
    from strength_coach.store import repositories

    store = build_synthetic_store(sessions=36)
    try:
        conn = store.connection
        _enable(conn, RUST_CLI)
        document = rust_export.build_document(
            conn, for_date=FOR_DATE, session_type="squat", seed=42
        )
        main_pool = [
            c["exercise_id"]
            for slot in document["slots"]
            if slot["role"] == "main"
            for c in slot["candidates"]
        ]
        assert main_pool
        repositories.append_athlete_constraint(
            conn,
            kind="contraindication",
            region="knee",
            severity="hard_exclude",
            forbidden_exercises=main_pool,
        )
        conn.commit()
        prescription = build_prescription(
            conn, for_date=FOR_DATE, session_type="squat"
        )
        assert prescription.items
        assert not any(item.essential for item in prescription.items)
        assert any(
            "accessory-only session: no eligible main lift" in warning
            for warning in prescription.warnings
        )
        notes = prescription.notes
        note = notes.get("injury_modified") or notes.get("modified_session")
        assert note is not None
        assert note["fallback"] == "accessory_only"
        assert note["requested_session_type"] == "squat"
        assert note["target_minutes"] == 30  # smallest minimum target
        omitted = {row["slot"] for row in note["omitted_slots"]}
        assert "squat_main" in omitted
        diagnostics = notes["resolver"]["rust"]["diagnostics"]
        outcome = diagnostics["accessory_only"]
        assert outcome["applied"] is True
        assert outcome["status"] in {"applied", "partial"}
        assert "squat_main" in outcome["omitted_essential_slot_ids"]
        preview = rust_prescriber.preview_parts(prescription)
        assert preview["accessory_only"]["applied"] is True
        assert preview["omitted_slots"]
        # Per-slot cap holds on every rescued item.
        assert all(item.sets <= 4 for item in prescription.items)
    finally:
        store.close()


def test_accessory_fallback_reuses_minimum_session_target(synthetic):
    """No separate fallback length: minimum default, capped by time fit."""
    from strength_coach.prescribe import minimum_session, rust_export

    config = minimum_session.MinimumSessionConfig.load()
    assert not hasattr(config, "accessory_fallback_target_minutes")
    assert (
        "minimum_session.accessory_fallback_target_minutes"
        not in settings_registry.BY_KEY
    )
    document = rust_export.build_document(
        synthetic.connection, for_date=FOR_DATE, session_type="squat", seed=42
    )
    fit = document["session_fit"]
    assert fit["accessory_fallback_enabled"] is True
    assert "accessory_fallback_target_minutes" not in fit["config"]
    assert fit["config"]["default_target_minutes"] == config.default_target_minutes


def test_checker_rederives_load_fact_and_accessory_fill():
    """Tampered load fact / fill / outcome are checker violations."""
    from strength_coach.prescribe import rust_validity

    document = json.loads(
        (ROOT / "rust" / "fixtures" / "session-input.json").read_text()
    )
    output = json.loads(
        (ROOT / "rust" / "fixtures" / "session-output-resolved.json").read_text()
    )
    assert rust_validity.validate_output(document, output) == []

    # Tampering with the raw history the fact derives from
    # (override withdrawn, a prior load instead) re-derives a
    # different fact and the output no longer validates.
    tampered = copy.deepcopy(document)
    tampered["history"]["overrides"] = [
        row for row in tampered["history"]["overrides"]
        if row["exercise_id"] != "synthetic_ssb_squat"
    ]
    tampered["history"]["load_sets"] = [{
        "set_id": 1, "session_id": "s1",
        "exercise_id": "synthetic_ssb_squat", "date": "2027-01-01",
        "load_kg": 80.0, "load_basis": "total", "reps": 5.0,
        "rir": 2.0, "is_working_set": True, "flags": [],
        "velocity_mps": None,
    }]
    codes = {v.code for v in rust_validity.validate_output(tampered, output)}
    assert codes & {"load_fact_invalid", "load_inconsistent"}, codes

    tampered_output = copy.deepcopy(output)
    tampered_output["assignment"][0]["accessory_fill_sets"] = 3
    codes = {
        v.code for v in rust_validity.validate_output(document, tampered_output)
    }
    assert "scheme_mismatch" in codes

    tampered_output = copy.deepcopy(output)
    tampered_output["diagnostics"]["accessory_only"]["applied"] = True
    codes = {
        v.code for v in rust_validity.validate_output(document, tampered_output)
    }
    assert "accessory_only_mismatch" in codes


def test_validity_reuses_a_prepared_document(monkeypatch):
    """The guard can reuse a supplied prepared input without re-deriving it."""
    from strength_coach.prescribe import rust_validity

    document = json.loads(
        (ROOT / "rust" / "fixtures" / "session-input.json").read_text()
    )
    output = json.loads(
        (ROOT / "rust" / "fixtures" / "session-output-resolved.json").read_text()
    )
    prepared = rust_validity.prepare_document(document)
    before = copy.deepcopy(prepared)

    def unexpected(*_args, **_kwargs):
        raise AssertionError(
            "validate_output re-derived a supplied prepared document"
        )

    monkeypatch.setattr(rust_validity, "_prepare_document", unexpected)
    assert rust_validity.validate_output(document, output, prepared=prepared) == []
    assert prepared == before


@requires_cli
def test_invalid_load_fact_amendment_fails_409(synthetic, monkeypatch):
    """An inconsistent load fact refuses as 409, never hybrid."""
    from strength_coach.web import plan_amendments

    conn = synthetic.connection
    _enable(conn, RUST_CLI)
    # The load fact is core-derived (schema v21); simulate the
    # core's invalid-fact refusal at the CLI boundary.
    from strength_coach.prescribe import rust_prescriber
    from strength_coach.prescribe.resolver import ResolverBuildError

    def refuse(*_args, **_kwargs):
        raise ResolverBuildError(
            "assignment_search",
            "rust resolver rejected the input document",
            details={
                "rust_failure": "invalid_input",
                "error_detail": "invalid load fact for bench_press",
            },
        )

    monkeypatch.setattr(rust_prescriber, "run_rust_cli", refuse)
    with pytest.raises(plan_amendments.PlanAmendmentError) as excinfo:
        plan_amendments._build_replacement_item(
            conn,
            for_date=FOR_DATE,
            session_type="bench_squat",
            exercise_id="bench_press",
            sets=3,
            reps_low=3,
            reps_high=5,
            rir_target=2,
            rest_s=180,
            essential=True,
            order_index=1,
            groups=[],
            substitution_for="ssb_squat", plan={},
        )
    assert excinfo.value.status == 409
    assert excinfo.value.code == "rust_substitution_failed"
    assert "invalid load fact" in excinfo.value.message


def test_top_set_note_maps_core_safety_override_reason_code() -> None:
    """#105: a core safety-override outcome keeps the frozen
    reason code instead of collapsing to blocked_by_design."""
    note = rust_prescriber._top_set_note(
        {
            "status": "fallback",
            "reason": "safety_override",
            "top_set": None,
            "back_offs": [],
        }
    )
    assert note["status"] == "fallback"
    assert note["reason_code"] == "safety_override"
    assert "injury preference" in note["reason"]


def test_load_fact_error_allows_bodyweight_fact_in_e1rm_slot() -> None:
    from strength_coach.prescribe import rust_validity

    slot = {
        "scheme": {"power": False, "load_source": "e1rm", "quality_stop": None}
    }
    candidate = {
        "exercise_id": "bodyweight_accessory",
        "bodyweight": True,
        "loadable": False,
        "time_based": False,
        "e1rm_basis": None,
        "load_fact": {
            "kind": "bodyweight",
            "base_load_kg": 0.0,
            "prior_load_kg": None,
            "decision": None,
            "evidence_ref": None,
            "unknown_reason": None,
        },
    }
    assert rust_validity.load_fact_error(slot, candidate) is None


@requires_cli
def test_flag_on_explicit_accessory_only_session(synthetic):
    """Schema v24: selecting the accessory type resolves flag-on.

    The adapter shapes the synthetic cross-template pool to the
    requested target; the core searches the shaped slots. No
    essential/main item, no top set, explicit minimum note.
    """
    conn = synthetic.connection
    _enable(conn, RUST_CLI)
    prescription = build_prescription(
        conn, for_date=FOR_DATE, session_type="accessory",
        minimum_session=True, minimum_target_minutes=30,
    )
    assert prescription.session_type == "accessory"
    assert prescription.items
    assert not any(item.essential for item in prescription.items)
    assert all(item.sets <= 4 for item in prescription.items)
    note = prescription.notes["minimum_session"]
    assert note["accessories_only"] is True
    assert note["target_minutes"] == 30
    assert note["status"] == "applied"
    assert note["applied"] is True
    assert note["retained_slots"]
    assert note["omitted_required_patterns"] == []
    assert prescription.notes["top_set"]["status"] == "not_applicable"
    assert "volume_budget" not in prescription.notes
    assert prescription.notes["volume_panel"] is None
    generated = prescription.notes["resolver"]["generated_session"]
    validate_snapshot(generated)
    diagnostics = prescription.notes["resolver"]["rust"]["diagnostics"]
    assert diagnostics["minimum"]["accessories_only"] is True
    assert diagnostics["accessory_only"]["applied"] is False


@requires_cli
def test_flag_on_accessory_sets_are_core_owned(synthetic, monkeypatch):
    """The core shapes, fills and caps; finalisation changes nothing (#155, #157 B1)."""
    from strength_coach.prescribe import rust_prescriber, rust_validity

    conn = synthetic.connection
    _enable(conn, RUST_CLI)
    seen = {}
    convert = rust_prescriber.convert

    def spy(document, output, **kwargs):
        seen.update(document=document, output=output)
        return convert(document, output, **kwargs)

    monkeypatch.setattr(rust_prescriber, "convert", spy)
    # Training is recent here, so under-MEV groups are judged and topped up.
    prescription = build_prescription(
        conn, for_date="2026-07-20", session_type="accessory",
    )
    assignment = seen["output"]["assignment"]
    assert any(row["under_mev_added_sets"] for row in assignment)
    assert any(row["accessory_fill_sets"] for row in assignment)
    # The fill runs after the top-up, so no slot ends above the cap.
    assert all(item.sets <= 4 for item in prescription.items)
    assert [(item.exercise_id, item.sets) for item in prescription.items] == [
        (row["exercise_id"], row["sets"]) for row in assignment
    ]
    shape = seen["output"]["diagnostics"]["accessory_shape"]
    note = prescription.notes["minimum_session"]
    assert note["retained_slots"] == shape["retained_slot_ids"]
    assert note["added_sets"] == shape["added_sets"]
    # The note states an estimate even when the minimum stage cannot run.
    assert note["after_minutes"] is not None
    assert rust_validity.validate_output(seen["document"], seen["output"]) == []
    tampered = copy.deepcopy(seen["output"])
    tampered["diagnostics"]["accessory_shape"]["added_sets"] += 1
    codes = {v.code for v in rust_validity.validate_output(seen["document"], tampered)}
    assert "accessory_shape_mismatch" in codes


@requires_cli
def test_flag_on_minimum_accessories_only_on_normal_type(synthetic):
    """Accessories-only on a normal type is the same accessory
    session flag-on, including the profile-maximum fill target
    when no minimum target is stated."""
    conn = synthetic.connection
    _enable(conn, RUST_CLI)
    prescription = build_prescription(
        conn, for_date=FOR_DATE, session_type="squat",
        minimum_session=True, minimum_accessories_only=True,
        minimum_target_minutes=30, top_set_intent="preferred",
    )
    assert prescription.session_type == "accessory"
    assert prescription.items
    assert not any(item.essential for item in prescription.items)
    assert prescription.notes["minimum_session"]["accessories_only"] is True
    assert any(
        "Top set not applied: accessory-only" in warning
        for warning in prescription.warnings
    )
    # No stated target: shaped to the profile maximum (180 on the
    # synthetic store), which is not a YAML minimum target — the
    # typed accessories-only request licenses it in the core.
    full = build_prescription(conn, for_date=FOR_DATE, session_type="accessory")
    assert full.session_type == "accessory"
    assert full.items
    assert full.notes["minimum_session"]["target_minutes"] == 180
    assert full.notes["minimum_session"]["status"] == "applied"


@requires_cli
def test_flag_on_accessory_injury_emptied_slot_omitted():
    """A shaped slot whose pool injury/veto empties is omitted
    explicitly; the rest of the accessory session still resolves."""
    from strength_coach.prescribe import rust_export
    from strength_coach.store import repositories

    store = build_synthetic_store(sessions=36)
    try:
        conn = store.connection
        _enable(conn, RUST_CLI)
        document = rust_export.build_document(
            conn, for_date=FOR_DATE, session_type="accessory", seed=42,
            accessory_target_minutes=30,
        )
        # Exporter facts: typed shape, empty required patterns,
        # non-hinge-day flag, the whole non-essential pool.
        assert document["schema_version"] == 35
        assert document["session"]["session_type"] == "accessory"
        assert document["session"]["hinge_day_by_type"]["accessory"] is False
        assert document["constraints"]["required_patterns"] == []
        minimum = document["session_fit"]["minimum"]
        assert minimum == {
            "requested": True, "target_minutes": 30,
            "include_main": False, "accessories_only": True,
        }
        assert document["slots"]
        assert all(
            not slot["essential"] and slot["role"] != "main"
            for slot in document["slots"]
        )
        # Empty a slot the core keeps, not just one in the pool.
        kept = build_prescription(
            conn, for_date=FOR_DATE, session_type="accessory",
            minimum_session=True, minimum_target_minutes=30,
        ).notes["minimum_session"]["retained_slots"]
        emptied = next(s for s in document["slots"] if s["id"] == kept[0])
        repositories.append_athlete_constraint(
            conn,
            kind="contraindication",
            region="knee",
            severity="hard_exclude",
            forbidden_exercises=[
                c["exercise_id"] for c in emptied["candidates"]
            ],
        )
        conn.commit()
        prescription = build_prescription(
            conn, for_date=FOR_DATE, session_type="accessory",
            minimum_session=True, minimum_target_minutes=30,
        )
        assert prescription.items
        assert not any(item.essential for item in prescription.items)
        note = prescription.notes["minimum_session"]
        assert emptied["id"] in note["emptied_slots"]
        modified = (
            prescription.notes.get("injury_modified")
            or prescription.notes.get("modified_session")
        )
        assert modified is not None
        assert emptied["id"] in {
            row["slot"] for row in modified["omitted_slots"]
        }
    finally:
        store.close()


def test_flag_off_accessory_session_amendment_uses_the_synthetic_template(synthetic):
    from strength_coach.prescribe import engine

    conn = synthetic.connection
    _disable(conn)
    item, _warnings, _vbt = engine.resolve_replacement(
        conn, for_date=FOR_DATE, session_type="accessory",
        exercise_id="bent_over_row", sets=2, reps_low=8, reps_high=12,
        rir_target=2, rest_s=120, essential=False, order_index=0, plan={},
    )
    assert item.exercise_id == "bent_over_row"
    assert item.essential is False
    assert item.load_kg is not None


@requires_cli
def test_flag_on_accessory_session_amendment_reaches_the_forced_slot_path(synthetic):
    from strength_coach.prescribe import engine

    conn = synthetic.connection
    _enable(conn, RUST_CLI)
    item, _warnings, _vbt = engine.resolve_replacement(
        conn, for_date=FOR_DATE, session_type="accessory",
        exercise_id="bent_over_row", sets=2, reps_low=8, reps_high=12,
        rir_target=2, rest_s=120, essential=False, order_index=0, plan={},
    )
    assert item.exercise_id == "bent_over_row"
    assert item.essential is False
    assert item.load_kg is not None
    assert "rust_forced_substitution" in item.rationale_refs


@requires_cli
def test_flag_on_volume_drop_is_not_applied():
    """Issue #157 B5: a drop profile gets the normal session and is told so."""
    store = build_synthetic_store(sessions=12)
    conn = store.connection
    _enable(conn, RUST_CLI)
    normal = build_prescription(conn, for_date=FOR_DATE, session_type="squat")
    assert normal.notes["drop"] is None
    repositories.append_athlete_profile(
        conn, effective_from="2026-01-02", max_session_minutes=180,
        volume_budget_enabled=True, main_lift_policy="drop",
    )
    built = build_prescription(conn, for_date=FOR_DATE, session_type="squat")
    assert built.session_type == "squat"
    assert built.notes["drop"]["applied"] is False
    assert plan_requests.drop_confirmation_window(conn, FOR_DATE)["applies"] is False
    store.close()


def test_input_hash_is_order_independent_and_tracks_document_and_assignment() -> None:
    document = {"session": {"date": "2026-12-25", "seed": 7}, "rows": [{"a": 1, "b": 2.5}]}
    reordered = {"rows": [{"b": 2.5, "a": 1}], "session": {"seed": 7, "date": "2026-12-25"}}
    pairs = (("main", "squat"),)
    base = rust_prescriber.input_hash(document, pairs)
    assert rust_prescriber.input_hash(reordered, pairs) == base
    assert rust_prescriber.input_hash(document, (("main", "hinge"),)) != base
    assert rust_prescriber.input_hash({**document, "rows": []}, pairs) != base
    with pytest.raises(ValueError):
        rust_prescriber.input_hash({"load": float("nan")}, pairs)


def test_history_rows_from_frame_state_types_dates_and_gaps() -> None:
    """The bulk conversion gives the types, dates and missing values the core expects."""
    import pandas as pd

    from strength_coach.prescribe import rust_export

    frame = pd.DataFrame({
        "set_id": [1, 2], "session_id": ["s", "s"], "exercise_id": ["squat", "row"],
        "date": pd.to_datetime(["2026-12-01", "2026-12-02"]),
        "load_kg": [100.0, float("nan")], "load_basis": ["external", None],
        "reps": [5, 8], "rir": [2.0, float("nan")], "is_working_set": [True, False],
        "flags": ["a;b", ""], "stored_velocity": [0.4, float("nan")],
        "override_velocity": [0.5, float("nan")], "rep_velocity": [None, 0.3],
    })
    assert rust_export._history_rows_from_frame(frame) == [
        {"set_id": 1, "session_id": "s", "exercise_id": "squat", "date": "2026-12-01",
         "load_kg": 100.0, "load_basis": "external", "reps": 5.0, "rir": 2.0,
         "is_working_set": True, "flags": ["a", "b"], "velocity_mps": 0.5},
        {"set_id": 2, "session_id": "s", "exercise_id": "row", "date": "2026-12-02",
         "load_kg": None, "load_basis": None, "reps": 8.0, "rir": None,
         "is_working_set": False, "flags": [], "velocity_mps": 0.3},
    ]

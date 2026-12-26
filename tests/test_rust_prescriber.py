"""Flagged Rust prescriber (issue #80 step 2): synthetic data only.

Flag off must be byte-identical to the Python path; flag on runs
export -> Rust CLI -> validity gate -> conversion for all four session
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


def _disable(conn):
    _save(conn, {"rust_resolver.enabled": False, "rust_resolver.seed_override": -1})


def _stub(tmp_path: Path, mode: str) -> Path:
    """A stub CLI: delegates to the real binary, then misbehaves per mode."""
    script = tmp_path / f"stub-{mode}.py"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, subprocess, sys, time\n"
        f"MODE = {mode!r}\n"
        "data = sys.stdin.read()\n"
        "if MODE == 'timeout':\n"
        "    time.sleep(10)\n"
        "elif MODE == 'exit':\n"
        "    print(json.dumps({'error': {'code': 'boom', 'message': 'stub failure'}}))\n"
        "    sys.exit(2)\n"
        "elif MODE == 'badjson':\n"
        "    print('not json')\n"
        "else:\n"
        "    real = os.environ['RUST_REAL_CLI']\n"
        "    out = subprocess.run([real], input=data, capture_output=True, text=True)\n"
        "    doc = json.loads(out.stdout)\n"
        "    if MODE == 'infeasible':\n"
        "        doc = {'schema_version': doc['schema_version'], 'status': 'infeasible',\n"
        "               'assignment': [], 'diagnostics': doc.get('diagnostics') or {},\n"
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
        "    print(json.dumps(doc))\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


# ---------------------------------------------------------------------------
# Settings / UI surface
# ---------------------------------------------------------------------------


def test_rust_settings_registered_with_defaults_and_bounds(synthetic):
    conn = synthetic.connection
    _disable(conn)
    state = settings_profile.state(conn, FOR_DATE)
    resolved = state["resolved"]
    assert resolved["rust_resolver.enabled"] is False
    assert resolved["rust_resolver.cli_path"] == "rust/target/release/resolver-cli"
    assert resolved["rust_resolver.timeout_seconds"] == 30
    assert resolved["rust_resolver.seed_override"] == -1
    assert resolved["rust_resolver.node_budget"] == 250000
    for key in (
        "rust_resolver.enabled",
        "rust_resolver.cli_path",
        "rust_resolver.timeout_seconds",
        "rust_resolver.seed_override",
        "rust_resolver.node_budget",
    ):
        assert settings_registry.BY_KEY[key].group == "Rust resolver"
    # Round-trip through the profile store.
    _enable(conn, "/tmp/resolver-cli", **{"rust_resolver.timeout_seconds": 45})
    resolved = settings_profile.state(conn, FOR_DATE)["resolved"]
    assert resolved["rust_resolver.enabled"] is True
    assert resolved["rust_resolver.cli_path"] == "/tmp/resolver-cli"
    assert resolved["rust_resolver.timeout_seconds"] == 45
    assert resolved["rust_resolver.seed_override"] == 42
    _disable(conn)
    # Bounds are enforced by the registry definitions.
    with pytest.raises(ValueError):
        settings_registry.BY_KEY["rust_resolver.timeout_seconds"].validate(0)
    with pytest.raises(ValueError):
        settings_registry.BY_KEY["rust_resolver.seed_override"].validate(-2)
    with pytest.raises(ValueError):
        settings_registry.BY_KEY["rust_resolver.seed_override"].validate(2**53)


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
    assert rust_prescriber.seed_from_snapshot({"rust": {"seed": "9"}}) is None
    assert rust_prescriber.seed_from_snapshot(None) is None


# ---------------------------------------------------------------------------
# Flag off: byte-identical Python behaviour, no subprocess
# ---------------------------------------------------------------------------


def test_flag_off_is_byte_identical_and_never_runs_cli(synthetic, monkeypatch):
    conn = synthetic.connection
    _disable(conn)
    calls = []
    monkeypatch.setattr(
        rust_prescriber.subprocess,
        "run",
        lambda *a, **k: calls.append(a) or (_ for _ in ()).throw(AssertionError),
    )
    first = build_prescription(conn, for_date=FOR_DATE, session_type="bench_squat")
    # Explicitly storing the other rust settings (still disabled) must
    # not change the prescription bytes either.
    _save(
        conn,
        {
            "rust_resolver.cli_path": "/nonexistent/resolver-cli",
            "rust_resolver.timeout_seconds": 5,
            "rust_resolver.seed_override": 123,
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
def test_flag_on_top_set_groups_ordered(synthetic):
    conn = synthetic.connection
    _enable(conn, RUST_CLI, **{"resolver.top_set.mode": "preferred"})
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


def test_missing_binary_fails_without_fallback(synthetic, monkeypatch):
    conn = synthetic.connection
    _enable(conn, "/nonexistent/resolver-cli")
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
    stub = tmp_path / "not-executable"
    stub.write_text("#!/bin/sh\n")
    stub.chmod(0o644)
    _enable(conn, stub)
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
@pytest.mark.parametrize(
    "mode,failure",
    [
        ("infeasible", "infeasible"),
        ("tamper_load", "validity"),
        ("tamper_pool", "validity"),
    ],
)
def test_infeasible_and_tampered_output_fail(synthetic, tmp_path, monkeypatch, mode, failure):
    conn = synthetic.connection
    monkeypatch.setenv("RUST_REAL_CLI", str(RUST_CLI))
    stub = _stub(tmp_path, mode)
    _enable(conn, stub)
    with pytest.raises(ResolverBuildError) as excinfo:
        build_prescription(conn, for_date=FOR_DATE, session_type="bench_squat")
    assert excinfo.value.details["rust_failure"] == failure
    if failure == "validity":
        assert excinfo.value.stage == "final_integrity"
        assert excinfo.value.details["violations"]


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
    from strength_coach.features.lift_adjustment import LiftAdjustment
    from strength_coach.prescribe import engine

    monkeypatch.setattr(
        engine.lift_adjustment_feature,
        "compute",
        lambda sets, ids, date, calibration=None, entities=None: {
            "bench_press": LiftAdjustment(
                "bench_press", -0.2, True, {"e1rm": 0.1}, 9, "2026-09-01"
            )
        },
    )
    monkeypatch.setattr(
        engine.load_guard,
        "injury_ceiling_from_signal",
        lambda exercise_id, entity=None, *, signal, config=None: (
            ceiling if exercise_id == "bench_press" else 1.0
        ),
    )


@requires_cli
def test_per_lift_step_down_and_injury_ceiling_reduce_rust_load(
    synthetic, monkeypatch
):
    """Triggered lift + ceiling: one RIR step absorbed by the top set."""
    from strength_coach.prescribe import engine

    conn = synthetic.connection
    _enable(conn, RUST_CLI, **{"resolver.top_set.mode": "preferred"})
    _triggered_lift_and_ceiling(monkeypatch, 0.6)
    engine.clear_prescription_cache()
    prescription = build_prescription(
        conn, for_date=FOR_DATE, session_type="bench_hinge"
    )
    main = next(i for i in prescription.items if i.exercise_id == "bench_press")
    note = prescription.notes["top_set"]
    assert note["status"] == "applied"
    # Ceiling ladder 0.6 -> 0.95/RIR+1, lift step-down -> 0.90/RIR+1:
    # top RIR capped at the fallback ceiling, back-off RIR raised.
    assert [group.rir_target for group in main.set_groups] == [2, 3]
    assert main.load_kg == main.set_groups[-1].load_kg < note["top_set_load_kg"]
    assert main.load_factor == pytest.approx(0.81)
    assert "injury_ceiling:0.60" in main.rationale_refs
    assert "per_lift_adjustment:-0.200" in main.rationale_refs
    assert prescription.notes["per_lift_adjustment"]["bench_press"]["triggered"]
    assert any("injury ceiling applied" in w for w in prescription.warnings)
    # Warm-up ramp rebuilt from the reduced load.
    assert main.warmup[-1].load_kg == main.load_kg
    _save(conn, {"resolver.top_set.mode": "off"})


@requires_cli
def test_two_step_reduction_dismantles_top_set(synthetic, monkeypatch):
    from strength_coach.prescribe import engine

    conn = synthetic.connection
    _enable(conn, RUST_CLI, **{"resolver.top_set.mode": "preferred"})
    _triggered_lift_and_ceiling(monkeypatch, 0.5)
    engine.clear_prescription_cache()
    prescription = build_prescription(
        conn, for_date=FOR_DATE, session_type="bench_hinge"
    )
    main = next(i for i in prescription.items if i.exercise_id == "bench_press")
    assert main.set_groups == ()
    assert prescription.notes["top_set"]["status"] == "fallback"
    assert prescription.notes["top_set"]["reason_code"] == "blocked_by_design"
    # The 20% automatic-stack cap floors the cumulative factor.
    assert main.load_factor == pytest.approx(0.8)
    assert "automatic_load_cap" in main.rationale_refs
    _save(conn, {"resolver.top_set.mode": "off"})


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
    assert set(off.notes) <= set(on.notes)
    assert set(on.notes) - set(off.notes) == {"volume_ledger", "resolver"}
    # Deliberate drops are explicit in notes, never silently absent.
    assert on.notes["continuity_calibration"]["status"] == "not_applied"
    assert on.notes["volume_budget"]["status"] in {"not_applied", "disabled"}
    assert on.notes["compensation"]["status"] in {"not_applied", "disabled"}
    assert on.notes["recovery_guard"]["status"]
    assert on.notes["drop"] is None
    _disable(conn)


@requires_cli
def test_deload_blocks_top_set_and_reduces_once(synthetic):
    from strength_coach.features.deload import DeloadDecision
    from strength_coach.prescribe import engine

    conn = synthetic.connection
    _enable(conn, RUST_CLI, **{"resolver.top_set.mode": "preferred"})
    engine.clear_prescription_cache()
    prescription = build_prescription(
        conn,
        for_date=FOR_DATE,
        session_type="bench_hinge",
        deload_decision=DeloadDecision(reason="test deload", trigger="scheduled"),
    )
    main = next(i for i in prescription.items if i.exercise_id == "bench_press")
    assert prescription.notes["top_set"]["status"] == "fallback"
    assert "deload" in prescription.notes["top_set"]["reason"]
    assert main.set_groups == ()
    assert prescription.notes["deload"]["load_multiplier"] == pytest.approx(0.9)
    # Core continuity factor 0.9 stands; the Python deload reducer is
    # the only deload cut (no core deload modifier to square it).
    assert main.load_factor == pytest.approx(0.9)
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

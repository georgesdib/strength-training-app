"""P3 corpus harness + validity checker (issue #80): synthetic data only.

Generated history at multiple scales (including gaps), harness end-to-end
against the real Rust CLI when the release binary has been built, and
validity negative tests: tampered Rust output must be caught. No real
history is read or committed; every exercise, load and date is invented
or derived from the synthetic pools the exporter produces for an
in-memory store.
"""

from __future__ import annotations

import copy
import datetime as dt
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

from strength_coach.store import db, repositories

ROOT = Path(__file__).resolve().parents[1]
RUST_CLI = ROOT / "rust" / "target" / "release" / "resolver-cli"


def _load_tool(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


corpus = _load_tool("rust_corpus")
validity = _load_tool("rust_validity")
exporter = _load_tool("export_resolver_input")

SESSION_TYPES = ("squat", "hinge", "bench_squat", "bench_hinge")


def build_synthetic_store(path: str = ":memory:", *, sessions: int = 36) -> db.Store:
    """Generated history: rotating session types, gaps, rated pools.

    Reuses the exporter-test synthetic-store pattern (in-memory store,
    synthetic profile/ratings) extended with materialised actual
    sessions (session + raw_row + clean_set, as in
    ``evaluator_ab._previous_workout``). Performed exercises rotate
    through each template slot's first pool candidates so e1RM bases,
    last-used dates and previous choices exist as-of later sessions.
    Two long gaps (after sessions 12 and 24) are included on purpose:
    the corpus must include gaps, not filter them out.
    """
    store = db.Store(path)
    conn = store.connection
    repositories.append_athlete_profile(
        conn, effective_from="2026-01-01", max_session_minutes=180
    )
    pools: dict[str, list[list[str]]] = {}
    all_ids: set[str] = set()
    for session_type in SESSION_TYPES:
        document = exporter.build_document(
            conn, for_date="2026-02-02", session_type=session_type, seed=42
        )
        pools[session_type] = [
            [c["exercise_id"] for c in slot["candidates"][:3]]
            for slot in document["slots"]
            if slot["candidates"]
        ]
        for slot in document["slots"]:
            all_ids.update(c["exercise_id"] for c in slot["candidates"])
    for exercise_id in sorted(all_ids):
        repositories.append_exercise_suitability(
            conn,
            exercise_id=exercise_id,
            rated_on="2026-01-02",
            can_do=True,
            will_do=True,
            feels_bad=False,
        )
    for index, exercise_id in enumerate(sorted(all_ids)):
        conn.execute(
            "INSERT INTO exercise_dwell_state (exercise_id, done_count, updated_at) "
            "VALUES (?, ?, '2026-01-02T00:00:00Z')",
            (exercise_id, index % 6),
        )

    raw_row = 0
    date = dt.date(2026, 2, 2)
    for index in range(sessions):
        if index == 12:
            date += dt.timedelta(days=21)  # gap: holiday / illness break
        if index == 24:
            date += dt.timedelta(days=35)  # longer gap: continuity territory
        session_type = SESSION_TYPES[index % len(SESSION_TYPES)]
        session_id = f"synthetic-{index:02d}"
        performed: list[str] = []
        for slot_index, candidates in enumerate(pools[session_type]):
            performed.append(
                candidates[(index // len(SESSION_TYPES) + slot_index) % len(candidates)]
            )
        performed = list(dict.fromkeys(performed))
        conn.execute(
            "INSERT INTO session (session_id, occurred_on, workout_label, "
            "set_count, working_set_count, exercise_count, main_lifts, "
            "session_type, source) VALUES (?, ?, 'synthetic', ?, ?, ?, ?, ?, 'workout')",
            (
                session_id,
                date.isoformat(),
                3 * len(performed),
                3 * len(performed),
                len(performed),
                json.dumps(performed[:1]),
                session_type,
            ),
        )
        for exercise_id in performed:
            load = 30.0 + (sum(exercise_id.encode()) % 90)
            for _ in range(3):
                raw_row += 1
                conn.execute(
                    "INSERT INTO raw_row (table_name, source_row, file_sha256, payload) "
                    "VALUES ('training', ?, ?, ?)",
                    (raw_row, f"synthetic-{raw_row}", json.dumps({"exercise": exercise_id})),
                )
                raw_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                conn.execute(
                    "INSERT INTO clean_set (raw_id, session_id, occurred_on, "
                    "exercise_id, raw_exercise, load_kg, load_basis, reps, "
                    "reps_unit, rir, rir_source, velocity_present, "
                    "is_working_set, flags) VALUES (?, ?, ?, ?, ?, ?, "
                    "'external', 5, 'reps', 2, 'logged', 0, 1, '[]')",
                    (
                        raw_id,
                        session_id,
                        date.isoformat(),
                        exercise_id,
                        exercise_id,
                        load,
                    ),
                )
        date += dt.timedelta(days=3)
    conn.commit()
    return store


@pytest.fixture(scope="module")
def synthetic_store():
    store = build_synthetic_store(sessions=36)
    yield store
    store.close()


# ---------------------------------------------------------------------------
# Corpus selection at multiple scales, gaps included
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("requested", [6, 18, 36])
def test_select_sessions_scales_and_gaps(synthetic_store, requested: int) -> None:
    selected = corpus.select_sessions(synthetic_store.connection, requested)
    assert selected["actual_total"] == 36
    assert len(selected["sessions"]) == requested
    dates = [s["date"] for s in selected["sessions"]]
    assert dates == sorted(dates)
    assert {s["session_type"] for s in selected["sessions"]} <= set(SESSION_TYPES)
    if requested == 36:
        gaps = [
            s["gap_days_from_previous_actual"]
            for s in selected["sessions"]
            if s["gap_days_from_previous_actual"] is not None
        ]
        assert max(gaps) >= 35  # the long gap is included, not filtered


def test_select_sessions_thin_history_is_graceful() -> None:
    store = build_synthetic_store(sessions=3)
    try:
        selected = corpus.select_sessions(store.connection, 36)
    finally:
        store.close()
    assert len(selected["sessions"]) == 3
    assert selected["actual_total"] == 3


def test_select_sessions_excludes_voided_unknown_and_empty(synthetic_store) -> None:
    conn = synthetic_store.connection
    conn.execute(
        "INSERT INTO session (session_id, occurred_on, set_count, "
        "working_set_count, exercise_count, session_type, voided) "
        "VALUES ('synthetic-voided', '2026-08-01', 1, 1, 1, 'squat', 1)"
    )
    conn.execute(
        "INSERT INTO session (session_id, occurred_on, set_count, "
        "working_set_count, exercise_count, session_type) "
        "VALUES ('synthetic-cardio', '2026-08-02', 1, 1, 1, 'cardio')"
    )
    conn.execute(
        "INSERT INTO session (session_id, occurred_on, set_count, "
        "working_set_count, exercise_count, session_type) "
        "VALUES ('synthetic-empty', '2026-08-03', 0, 0, 0, 'squat')"
    )
    try:
        selected = corpus.select_sessions(conn, 36)
    finally:
        conn.rollback()
    assert len(selected["sessions"]) == 36
    assert selected["excluded"]["voided"] == 1
    assert selected["excluded"]["session_type:cardio"] == 1
    assert selected["excluded"]["no_working_sets"] == 1


# ---------------------------------------------------------------------------
# Load buckets, classification, budget verdict (pure units)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rust_load", "python_load", "increment", "bucket"),
    [
        (100.0, 100.0, 2.5, "exact"),
        (102.5, 100.0, 2.5, "one_increment"),
        (104.0, 100.0, 2.5, "within_5pct"),
        (110.0, 100.0, 2.5, "beyond_5pct"),
        (None, 100.0, 2.5, "incomparable"),
        (100.0, None, 2.5, "incomparable"),
        (None, None, 2.5, "both_unknown"),
    ],
)
def test_load_bucket(rust_load, python_load, increment, bucket) -> None:
    assert corpus.load_bucket(rust_load, python_load, increment) == bucket


def _fixture() -> tuple[dict, dict]:
    document = json.loads(
        (ROOT / "rust" / "fixtures" / "session-input.json").read_text(encoding="utf-8")
    )
    output = json.loads(
        (ROOT / "rust" / "fixtures" / "session-output-resolved.json").read_text(
            encoding="utf-8"
        )
    )
    return document, output


def _python_items_matching(output: dict) -> list[dict]:
    return [
        {
            "exercise_id": entry["exercise_id"],
            "sets": entry["sets"],
            "reps_low": entry["reps_low"],
            "reps_high": entry["reps_high"],
            "rir_target": entry["effective_rir"],
            "load_kg": entry["load_kg"],
            "rounding_increment_kg": 2.5,
            "load_basis": "synthetic",
            "unknown_load_reason": None,
            "load_factor": 1.0,
            "e1rm_kg": entry["adjusted_e1rm_kg"],
        }
        for entry in output["assignment"]
    ]


def test_classify_identical_and_different_valid() -> None:
    document, output = _fixture()
    rust = {"ok": True, "output": output}
    python = {"ok": True, "items": _python_items_matching(output)}
    result = corpus.classify(document, rust, [], python)
    assert result["category"] == "identical"
    assert result["selection_identical"] is True

    python["items"][1]["load_kg"] += 20.0  # same exercises, load diverges
    result = corpus.classify(document, rust, [], python)
    assert result["category"] == "different_valid"
    assert "load" in result["first_diverging_step"]
    beyond = [c for c in result["load_comparisons"] if c["bucket"] == "beyond_5pct"]
    assert len(beyond) == 1
    assert "rust_modifier_reasons" in beyond[0]

    python = {"ok": True, "items": _python_items_matching(output)}
    python["items"][1]["exercise_id"] = "not_in_any_pool"
    result = corpus.classify(document, rust, [], python)
    assert result["category"] == "different_valid"
    assert "candidate pool" in result["first_diverging_step"]


def test_classify_failure_categories() -> None:
    document, output = _fixture()
    infeasible = {
        "status": "infeasible",
        "schema_version": 24,
        "infeasibility": {"constraint": "spinal_cap", "slot_id": None, "detail": "x"},
        "diagnostics": {"search": {"nodes_visited": 10, "node_budget": 100}},
        "warnings": [],
    }
    ok_python = {"ok": True, "items": _python_items_matching(output)}
    failed_python = {"ok": False, "items": [], "error": "boom"}
    assert (
        corpus.classify(document, {"ok": True, "output": infeasible}, [], ok_python)[
            "category"
        ]
        == "rust_infeasible_python_ok"
    )
    assert (
        corpus.classify(document, {"ok": True, "output": infeasible}, [], failed_python)[
            "category"
        ]
        == "both_failed"
    )
    assert (
        corpus.classify(document, {"ok": True, "output": output}, [], failed_python)[
            "category"
        ]
        == "python_failed_rust_ok"
    )
    violation = validity.Violation("load_inconsistent", "tampered")
    assert (
        corpus.classify(document, {"ok": True, "output": output}, [violation], ok_python)[
            "category"
        ]
        == "rust_invalid"
    )


def _record(nodes: int, budget: int, bound: bool, raised=None) -> dict:
    return {
        "rust": {
            "search": {
                "nodes_visited": nodes,
                "node_budget": budget,
                "budget_bound": bound,
            }
        },
        "raised_budget": raised,
    }


def test_budget_verdict_rule_branches() -> None:
    assert corpus.budget_verdict([])["code"] == "inconclusive"

    stands = corpus.budget_verdict([_record(100, 200_000, False)] * 10)
    assert stands["code"] == "exhaustive_stands"

    raised_match = {
        "ok": True,
        "search": {"nodes_visited": 558_000, "budget_bound": False},
        "selection_matches_best_so_far": True,
    }
    raise_it = corpus.budget_verdict(
        [_record(200_000, 200_000, True, raised_match)] * 10
    )
    assert raise_it["code"] == "raise_budget"
    assert raise_it["recommended_budget_at_least"] == 558_000

    raised_changed = {**raised_match, "selection_matches_best_so_far": False}
    beam = corpus.budget_verdict(
        [_record(200_000, 200_000, True, raised_changed)] * 10
    )
    assert beam["code"] == "beam_fallback_design"

    raised_still_bound = {
        "ok": True,
        "search": {"nodes_visited": 5_000_000, "budget_bound": True},
        "selection_matches_best_so_far": True,
    }
    beam = corpus.budget_verdict(
        [_record(200_000, 200_000, True, raised_still_bound)] * 10
    )
    assert beam["code"] == "beam_fallback_design"


# ---------------------------------------------------------------------------
# Validity checker: fixture passes, tampering is caught
# ---------------------------------------------------------------------------


def test_validity_fixture_is_valid() -> None:
    document, output = _fixture()
    assert validity.validate_output(document, output) == []


def test_validity_continuity_tampering_caught() -> None:
    # Schema v21: the calibration is re-derived from the raw
    # continuity rows/policy and the diagnostics outcome from
    # that fit; tampering with either side is caught.
    document, output = _fixture()
    assert output["diagnostics"]["continuity"]["bands"]["medium"]["applied"]

    tampered_doc = copy.deepcopy(document)
    for row in tampered_doc["history"]["continuity_sets"]:
        if row["date"] == "2026-02-09":
            row["load_kg"] = 90.0
    codes = [v.code for v in validity.validate_output(tampered_doc, output)]
    assert "continuity_mismatch" in codes, codes

    tampered_doc = copy.deepcopy(document)
    tampered_doc["history"]["continuity_policy"]["allow_relax_fixed"] = False
    codes = [v.code for v in validity.validate_output(tampered_doc, output)]
    assert "continuity_mismatch" in codes, codes

    tampered_out = copy.deepcopy(output)
    tampered_out["diagnostics"]["continuity"]["bands"]["medium"]["factor"] = 0.95
    codes = [v.code for v in validity.validate_output(document, tampered_out)]
    assert "continuity_mismatch" in codes, codes

    tampered_out = copy.deepcopy(output)
    tampered_out["assignment"][0]["load_reduction"]["continuity_factor"] = 0.9
    codes = [v.code for v in validity.validate_output(document, tampered_out)]
    assert "load_reduction_mismatch" in codes, codes


def test_validity_missing_absorbed_bump_limit_is_malformed() -> None:
    # DEC-RESOLVER-14 limit is supplied YAML policy: a document
    # without it is malformed, never judged against a compiled 1.
    document, output = _fixture()
    del document["constraints"]["top_set"]["max_absorbed_rir_bump"]
    codes = [v.code for v in validity.validate_output(document, output)]
    assert codes == ["max_absorbed_rir_bump_missing"]


def test_validity_infeasible_well_formed_and_error_invalid() -> None:
    document, output = _fixture()
    infeasible = {
        "status": "infeasible",
        "schema_version": 24,
        "infeasibility": {
            "constraint": "required_pattern_uncovered",
            "slot_id": None,
            "detail": "synthetic",
        },
        "diagnostics": {
            "search": {"nodes_visited": 5, "node_budget": 100},
            # Schema v14: calibration bands echo, no amended items.
            "continuity": {
                **output["diagnostics"]["continuity"],
                "items": [],
            },
            # Schema v15: accessory outcome always present.
            "accessory_only": output["diagnostics"]["accessory_only"],
            # Schema v23: structured deload evaluation survives
            # infeasibility.
            "deload_evaluation": output["diagnostics"]["deload_evaluation"],
        },
        "warnings": [],
    }
    assert validity.validate_output(document, infeasible) == []
    # #96: an infeasible result has no programme outcome to claim.
    for diagnostics in (
        {"undulation": {"cycle_week": 3, "plan": [], "applied": []}},
        {"under_mev": {"applied": True, "changes": ["x:y+1"],
                       "exercise_ids": ["y"], "injury_blocked": [],
                       "blocked": []}},
        {"deload": {"trigger": "scheduled"}},
        {"deload_suggestion": {"trigger": "scheduled", "applied": False}},
        {"load_adjustment": {"applied": True, "injury_ceiling_applied": True,
                             "lift_reduced": [], "per_lift": {}}},
        {"back_flare": {"held": [], "reviewed_unchanged": [], "dose": []}},
        {"trims": {"exposure": {}, "mrv": {}, "spinal": {}}},
        {"load_stack": {"floor": 0.8, "capped": ["invented_lift"]}},
    ):
        tampered = copy.deepcopy(infeasible)
        tampered["diagnostics"] = {**infeasible["diagnostics"], **diagnostics}
        codes = [v.code for v in validity.validate_output(document, tampered)]
        assert "malformed_infeasible" in codes, codes
    error = {"status": "error", "error": {"code": "invalid_input", "message": "x"}}
    assert [v.code for v in validity.validate_output(document, error)] == ["error_output"]


@pytest.mark.parametrize(
    ("name", "tamper", "expected_code"),
    [
        (
            "pool containment",
            lambda doc, out: out["assignment"][1].update(exercise_id="invented_lift"),
            "pool_containment",
        ),
        (
            "load invented upward",
            lambda doc, out: out["assignment"][1].update(
                load_kg=out["assignment"][1]["load_kg"] + 5.0
            ),
            "load_inconsistent",
        ),
        (
            "adjusted e1rm tampered",
            lambda doc, out: out["assignment"][1].update(adjusted_e1rm_kg=999.0),
            "load_inconsistent",
        ),
        (
            "warm-up rung dropped",
            lambda doc, out: out["assignment"][1]["warmups"].pop(),
            "warmup_ramp",
        ),
        (
            # Schema v11: the stored RIR 6 sentinel never appears
            # in the document; a rung stating it is malformed.
            "warm-up rung states numeric sentinel",
            lambda doc, out: out["assignment"][1]["warmups"][0].update(rir=6),
            "malformed_output",
        ),
        (
            "effective RIR states numeric sentinel",
            lambda doc, out: out["assignment"][1].update(effective_rir=6),
            "malformed_output",
        ),
        (
            "input technique cap above working scale",
            lambda doc, out: doc["session_fit"]["technique"].update(rir_cap=6),
            "rir_out_of_range",
        ),
        (
            "top-set load tampered",
            lambda doc, out: out["assignment"][1]["top_set"]["top_set"].update(
                load_kg=999.0
            ),
            "top_set_structure",
        ),
        (
            "choose-one both alternatives",
            lambda doc, out: out["assignment"].append(
                {
                    **copy.deepcopy(out["assignment"][-1]),
                    "slot_id": "core_isometric",
                    "exercise_id": "synthetic_plank",
                }
            ),
            "choose_one_exactly_one",
        ),
        (
            "spinal cap lowered under the assignment",
            lambda doc, out: (doc["constraints"]["spinal"].update(cap=0.1),
                              doc["trims"]["spinal"].update(cap=0.1)),
            "spinal_cap",
        ),
        (
            "required pattern added uncovered",
            lambda doc, out: doc["constraints"]["required_patterns"].append(
                "vertical_pull"
            ),
            "required_pattern_uncovered",
        ),
        (
            "scheme sets tampered",
            lambda doc, out: out["assignment"][1].update(sets=99),
            "scheme_mismatch",
        ),
        (
            "volume ledger tampered",
            lambda doc, out: out["volume_ledger"][0].update(after_sets=99.0),
            "volume_ledger",
        ),
        (
            "essential slot dropped",
            lambda doc, out: out["assignment"].pop(1),
            "essential_slot_missing",
        ),
        # Issue #96 programme shaping: final DUP scheme, under-MEV
        # obligation, diagnostics outcomes and warnings are all
        # re-derived by the checker, so tampering any of them fails.
        (
            "dup reps tampered",
            lambda doc, out: out["assignment"][1].update(reps_low=3, reps_high=5),
            "scheme_mismatch",
        ),
        (
            "dup scheme name tampered",
            lambda doc, out: out["assignment"][1].update(dup_scheme_name="strength"),
            "scheme_mismatch",
        ),
        (
            "power slot given a dup scheme",
            lambda doc, out: out["assignment"][0].update(dup_scheme_name="maximal"),
            "scheme_mismatch",
        ),
        (
            "under-mev added sets tampered",
            lambda doc, out: out["assignment"][3].update(under_mev_added_sets=0),
            "scheme_mismatch",
        ),
        (
            "under-mev set dropped from assignment",
            lambda doc, out: out["assignment"][3].update(sets=3),
            "scheme_mismatch",
        ),
        (
            "ledger ignores under-mev set",
            lambda doc, out: next(
                row for row in out["volume_ledger"]
                if row["group"] == "horizontal_pull"
            ).update(session_sets=3.0, after_sets=8.0),
            "volume_ledger",
        ),
        (
            "time estimate ignores under-mev set",
            lambda doc, out: out.update(
                time_estimate_minutes=out["time_estimate_minutes"] - 2.5
            ),
            "time_estimate",
        ),
        (
            "undulation diagnostics tampered",
            lambda doc, out: out["diagnostics"]["undulation"].update(cycle_week=2),
            "undulation_mismatch",
        ),
        (
            "under-mev diagnostics tampered",
            lambda doc, out: out["diagnostics"]["under_mev"].update(
                applied=False, changes=[], exercise_ids=[]
            ),
            "under_mev_mismatch",
        ),
        (
            "dup week warning removed",
            lambda doc, out: out.update(warnings=[
                w for w in out["warnings"] if w["code"] != "dup_week"
            ]),
            "undulation_mismatch",
        ),
        (
            "flare state tampered",
            lambda doc, out: out["assignment"][1].update(flare_state="hold"),
            "back_flare_mismatch",
        ),
        (
            "dose load invented",
            lambda doc, out: out["assignment"][1].update(dose={"kind": "bodyweight"}),
            "back_flare_mismatch",
        ),
        (
            "load stack capped invented",
            lambda doc, out: out["assignment"][1].update(load_stack_capped=True),
            "load_stack_mismatch",
        ),
        (
            "load stack diagnostics tampered",
            lambda doc, out: out["diagnostics"]["load_stack"].update(
                capped=["synthetic_ssb_squat"]
            ),
            "load_stack_mismatch",
        ),
        (
            "trim diagnostics tampered",
            lambda doc, out: out["diagnostics"]["trims"]["spinal"].update(
                applied=True
            ),
            "trim_mismatch",
        ),
        (
            "mod-vol-002 warning removed",
            lambda doc, out: out.update(warnings=[
                w for w in out["warnings"] if w["code"] != "under_mev_applied"
            ]),
            "under_mev_mismatch",
        ),
    ],
)
def test_validity_negative_tampering_caught(name, tamper, expected_code) -> None:
    document, output = _fixture()
    document = copy.deepcopy(document)
    output = copy.deepcopy(output)
    tamper(document, output)
    codes = [v.code for v in validity.validate_output(document, output)]
    assert expected_code in codes, f"{name}: {codes}"


def test_validity_ineligible_chosen_caught() -> None:
    document, output = _fixture()
    # Derived dwell wraps modulo the target (schema v21), so no
    # candidate sits at the dwell cap; synthetic_paused_squat is
    # cannot-do. Choosing an ineligible candidate must be caught.
    for exercise_id, code in [
        ("synthetic_paused_squat", "ineligible_chosen"),
        ("synthetic_squat_to_box", "ineligible_chosen"),  # constraint veto
    ]:
        tampered = copy.deepcopy(output)
        tampered["assignment"][1]["exercise_id"] = exercise_id
        codes = [v.code for v in validity.validate_output(document, tampered)]
        assert code in codes, f"{exercise_id}: {codes}"


# ---------------------------------------------------------------------------
# Harness end-to-end on synthetic history (real Rust CLI)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not RUST_CLI.exists(),
    reason="release resolver-cli not built (cargo build --release -p resolver-cli)",
)
@pytest.mark.parametrize("sessions", [3, 6])
def test_harness_end_to_end_synthetic(synthetic_store, sessions: int) -> None:
    report = corpus.run_corpus(
        synthetic_store.connection,
        sessions=sessions,
        seed=42,
        entropy_repeats=1,
        rust_cli=RUST_CLI,
        node_budget=3_000,  # small budget keeps the test fast; verdict logic is unit-tested
        raised_budget_multiplier=4,
        rust_timeout_seconds=60,
    )
    assert len(report["sessions"]) == sessions
    assert report["summary"]["sessions"] == sessions
    assert sum(report["summary"]["categories"].values()) == sessions
    for record in report["sessions"]:
        assert record["category"] in corpus.CATEGORIES
        # The independent checker must not false-flag real Rust output.
        assert record["rust"]["violations"] == [], record
        assert record["rust"]["search"]["nodes_visited"] <= 3_000
        assert len(record["entropy_repeats"]) == 1
        assert record["entropy_repeats"][0]["violations"] == []
        if record["rust"]["search"]["budget_bound"]:
            assert record["raised_budget"] is not None
            assert record["raised_budget"]["node_budget"] == 12_000
    markdown = corpus.render_markdown(report)
    assert "Budget verdict" in markdown
    assert "scaled" in markdown
    json.dumps(report)  # report is JSON-serialisable exactly as written


@pytest.mark.skipif(
    not RUST_CLI.exists(),
    reason="release resolver-cli not built (cargo build --release -p resolver-cli)",
)
def test_harness_cli_writes_report_and_is_read_only(tmp_path) -> None:
    db_path = tmp_path / "synthetic.db"
    store = build_synthetic_store(str(db_path), sessions=8)
    store.close()
    before = db_path.read_bytes()
    out_dir = tmp_path / "report"
    exit_code = corpus.main(
        [
            "--db",
            str(db_path),
            "--sessions",
            "4",
            "--seed",
            "42",
            "--entropy-repeats",
            "1",
            "--rust-cli",
            str(RUST_CLI),
            "--node-budget",
            "3000",
            "--raised-budget-multiplier",
            "4",
            "--out-dir",
            str(out_dir),
        ]
    )
    assert exit_code == 0
    report = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    assert len(report["sessions"]) == 4
    assert (out_dir / "report.md").exists()
    assert db_path.read_bytes() == before  # read-only: database untouched


def test_pre_profile_excluded_from_stats_and_exclusions_rendered() -> None:
    records = [
        {
            "date": "2025-08-27", "session_type": "squat",
            "category": "pre_profile", "export_seconds": 5.0,
            "rust": None, "python": None,
        },
        {
            "date": "2026-12-07", "session_type": "squat",
            "category": "rust_infeasible_python_ok", "export_seconds": 1.0,
            "rust": {
                "seconds": 0.02, "status": "infeasible", "selection": [],
                "assignment": [], "search": {"nodes_visited": 0, "node_budget": 250000},
                "violations": [],
                "infeasibility": {
                    "constraint": "no_eligible_candidate",
                    "slot_id": "bench_support",
                    "detail": "essential slot bench_support has no eligible candidate",
                },
                "exclusions": [
                    {
                        "slot_id": "bench_support",
                        "exercise_id": "bench_press_pause",
                        "reason": "injury_excluded",
                        "detail": "active injury region",
                    }
                ],
            },
            "python": {"seconds": 20.0, "ok": True, "items": []},
            "load_comparisons": [],
            "entropy_repeats": [],
            "raised_budget": None,
            "distinct_selections_with_entropy": 1,
            "gap_days_from_previous_actual": 5,
        },
    ]
    summary = corpus.summarise(records)
    assert summary["categories"]["pre_profile"] == 1
    assert summary["export_seconds"]["count"] == 1
    report = {
        "generated_at": "2026-12-26T00:00:00+00:00", "seed": 42,
        "entropy_repeats": 0, "raised_budget_multiplier": 25,
        "corpus": {
            "requested": 2, "actual_total": 2, "excluded": {},
            "sessions": records,
        },
        "sessions": records, "summary": summary,
    }
    markdown = corpus.render_markdown(report)
    assert "Infeasible sessions: exclusion reasons" in markdown
    assert "bench_press_pause" in markdown
    assert "injury_excluded" in markdown
    assert "pre_profile" in markdown


def test_validity_top_set_respects_supplied_would_apply_fact() -> None:
    """#88 regression: the checker mirrored core's mistake of reading
    main_lift instead of top_set_would_apply, so an applied top set on
    a supplied-false main candidate validated clean while the quality
    key said required-unsatisfied."""
    document, output = _fixture()
    main_slot = next(s for s in document["slots"] if s["role"] == "main")
    chosen = next(
        c for c in main_slot["candidates"] if c["exercise_id"] == "synthetic_ssb_squat"
    )
    assert chosen["main_lift"] is True and chosen["primary_compound"] is True
    chosen["primary_compound"] = False
    # Fixture output still claims an applied top set: now invalid.
    codes = [v.code for v in validity.validate_output(document, output)]
    assert "top_set_structure" in codes
    # Withholding structure as outside_policy validates clean.
    entry = next(e for e in output["assignment"] if e["slot_id"] == main_slot["id"])
    entry["top_set"] = {
        "status": "fallback", "reason": "outside_policy",
        "top_set": None, "back_offs": [],
    }
    # Ramp now derives from the straight load (111 kg after the
    # injury/per-lift reduction at maximal reps-low 1, issue #96),
    # not the top set.
    entry["warmups"] = [
        {"load_kg": 20.0, "reps": 10, "rir": "warm_up"},
        {"load_kg": 55.5, "reps": 5, "rir": "warm_up"},
        {"load_kg": 77.5, "reps": 3, "rir": "warm_up"},
        {"load_kg": 94.0, "reps": 2, "rir": "warm_up"},
    ]
    assert validity.validate_output(document, output) == []


def test_validity_safety_override_uses_final_injury_load() -> None:
    """#105: the core rewrites an outside-policy top set to
    fallback/safety_override under either intent only when the final
    injury load is active; the checker must mirror that policy."""
    document, output = _fixture()
    document["constraints"]["top_set"]["intent"] = "required"
    main_slot = next(s for s in document["slots"] if s["role"] == "main")
    chosen = next(
        c for c in main_slot["candidates"] if c["exercise_id"] == "synthetic_ssb_squat"
    )
    chosen["primary_compound"] = False
    entry = next(e for e in output["assignment"] if e["slot_id"] == main_slot["id"])
    entry["top_set"] = {
        "status": "fallback",
        "reason": "safety_override",
        "top_set": None,
        "back_offs": [],
    }
    entry["warmups"] = [
        {"load_kg": 20.0, "reps": 10, "rir": "warm_up"},
        {"load_kg": 55.5, "reps": 5, "rir": "warm_up"},
        {"load_kg": 77.5, "reps": 3, "rir": "warm_up"},
        {"load_kg": 94.0, "reps": 2, "rir": "warm_up"},
    ]
    # Active region (synthetic_shoulder, schema v19 raw rows)
    # linked to the chosen lift, but with no region weights the
    # injury load is zero, so outside_policy (not the safety
    # rewrite) is expected.
    codes = [v.code for v in validity.validate_output(document, output)]
    assert "top_set_structure" in codes
    document["settings"]["injury_preference"]["region_weights"][
        "synthetic_shoulder"
    ] = {"axial_spinal": 1.0}
    assert validity.validate_output(document, output) == []
    document["constraints"]["top_set"]["intent"] = "preferred"
    assert validity.validate_output(document, output) == []


def test_validity_mapped_pattern_relaxation_excuse_uses_covers() -> None:
    """#88: the relaxation excuse used exact candidate.pattern while
    search coverage uses the volume-target key, so an uncovered
    knee_flexion coverable by an eligible hamstring_eccentric candidate
    was falsely excused."""
    document, output = _fixture()
    document = copy.deepcopy(document)
    output = copy.deepcopy(output)
    row_slot = next(s for s in document["slots"] if s["id"] == "accessory_row")
    nordic = row_slot["candidates"][0]
    nordic["pattern"] = "hamstring_eccentric"
    nordic["volume_target_key"] = "knee_flexion"
    document["constraints"]["required_patterns"].append("knee_flexion")
    output["warnings"] = [
        {
            "code": "required_patterns_relaxed_omitted_slots",
            "message": "synthetic",
            "slot_id": None,
        }
    ]
    codes = [v.code for v in validity.validate_output(document, output)]
    assert "required_pattern_uncovered" in codes


def test_validity_malformed_output_never_raises() -> None:
    """#88: assignment [null] raised AttributeError out of the checker
    despite the never-raises contract. Seeded structural fuzz: random
    node replacements in the fixture output always yield violations
    (or a still-valid document), never an exception; the prescriber
    converts malformed output to ResolverBuildError."""
    import random

    from strength_coach.prescribe import rust_prescriber
    from strength_coach.prescribe.resolver import ResolverBuildError

    document, output = _fixture()
    malformed = copy.deepcopy(output)
    malformed["assignment"] = [None]
    codes = [v.code for v in validity.validate_output(document, malformed)]
    assert codes == ["malformed_output"]
    with pytest.raises(ResolverBuildError) as excinfo:
        rust_prescriber.convert(
            document,
            malformed,
            item_builder=lambda *a: (_ for _ in ()).throw(AssertionError),
            require_can_do=False,
        )
    assert excinfo.value.details["rust_failure"] == "validity"

    rng = random.Random(88)
    junk = [None, True, 0, 1.5, "x", [], {}, [None], {"a": None}]

    def paths(node, prefix=()):
        yield prefix
        if isinstance(node, dict):
            for key, value in node.items():
                yield from paths(value, (*prefix, key))
        elif isinstance(node, list):
            for index, value in enumerate(node):
                yield from paths(value, (*prefix, index))

    all_paths = [path for path in paths(output) if path]
    for _ in range(300):
        mutated = copy.deepcopy(output)
        for _ in range(rng.randint(1, 3)):
            path = rng.choice(all_paths)
            node = mutated
            try:
                for step in path[:-1]:
                    node = node[step]
                node[path[-1]] = copy.deepcopy(rng.choice(junk))
            except (KeyError, IndexError, TypeError):
                continue
        violations = validity.validate_output(document, mutated)
        assert isinstance(violations, list)


@pytest.mark.skipif(
    not RUST_CLI.exists(),
    reason="release resolver-cli not built (cargo build --release -p resolver-cli)",
)
def test_role_quality_yaml_values_change_rust_evaluation() -> None:
    """#88 PR2: YAML is authoritative — a class value supplied in
    settings.role_quality (exported from resolver-role-quality.v1.yaml)
    changes Rust evaluation; no compiled constant overrides it."""
    import subprocess

    document, _output = _fixture()
    mutated = copy.deepcopy(document)
    mutated["settings"]["role_quality"]["specificity"]["classes"]["same_lift"] = 9
    proc = subprocess.run(
        [str(RUST_CLI)],
        input=json.dumps(mutated),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    output = json.loads(proc.stdout)
    main = next(
        row for row in output["diagnostics"]["quality_key"]["role_classes"]
        if row["role"] == "main"
    )
    specificity = next(
        row for row in main["criteria"] if row["criterion"] == "specificity"
    )
    assert specificity["class"] == 9


def test_validity_structural_omitted_required_patterns() -> None:
    """#88 metadata: relaxation is read from the structural
    omitted_required_patterns output field, never the warning.
    Coverable-but-relaxed is an over-relaxation; genuinely uncoverable
    is excused; naming a non-required pattern fails."""
    document, output = _fixture()
    # Coverable: accessory_row's first candidate mapped to knee_flexion.
    doc = copy.deepcopy(document)
    out = copy.deepcopy(output)
    row_slot = next(s for s in doc["slots"] if s["id"] == "accessory_row")
    nordic = row_slot["candidates"][0]
    nordic["pattern"] = "hamstring_eccentric"
    nordic["volume_target_key"] = "knee_flexion"
    doc["constraints"]["required_patterns"].append("knee_flexion")
    out["omitted_required_patterns"] = ["knee_flexion"]
    codes = [v.code for v in validity.validate_output(doc, out)]
    assert "required_pattern_uncovered" in codes
    # Uncoverable: no candidate covers the required pattern at all.
    doc2 = copy.deepcopy(document)
    out2 = copy.deepcopy(output)
    doc2["constraints"]["required_patterns"].append("carry")
    out2["omitted_required_patterns"] = ["carry"]
    codes2 = [v.code for v in validity.validate_output(doc2, out2)]
    assert "required_pattern_uncovered" not in codes2
    # Non-required pattern named as omitted.
    out3 = copy.deepcopy(output)
    out3["omitted_required_patterns"] = ["carry"]
    codes3 = [v.code for v in validity.validate_output(document, out3)]
    assert "required_pattern_uncovered" in codes3


def test_rust_cli_present_when_required() -> None:
    """CI/REQUIRE_RUST_CLI: missing release binary fails, never skips."""
    if os.environ.get("REQUIRE_RUST_CLI") == "1" or os.environ.get("CI") == "true":
        assert RUST_CLI.exists(), (
            "REQUIRE_RUST_CLI/CI set but rust/target/release/resolver-cli "
            "is missing; build it before pytest "
            "(cargo build --manifest-path rust/Cargo.toml --release "
            "--locked -p resolver-cli)"
        )


def test_validity_safety_rederivation_catches_tampered_rows() -> None:
    """Schema v19: checker re-derives safety from raw rows, so an
    output that ignores a full flare / veto / cannot-do rating is
    a violation, not a pass."""
    document, output = _fixture()
    assert validity.validate_output(document, output) == []
    # Raise the synthetic shoulder flare to full: the chosen
    # indirect-linked lifts are now injury-excluded.
    tampered = copy.deepcopy(document)
    for row in tampered["safety"]["symptom_rows"]:
        if row["region"] == "synthetic_shoulder":
            row["level"] = 2
    codes = [v.code for v in validity.validate_output(tampered, output)]
    assert codes
    # A hard-exclude constraint on a chosen lift vetoes it.
    tampered = copy.deepcopy(document)
    tampered["safety"]["constraint_rows"].append({
        "constraint_id": 99, "supersedes_constraint_id": None,
        "retired": False, "kind": "synthetic", "region": "synthetic",
        "severity": "hard_exclude",
        "forbidden_exercises": ["synthetic_ssb_squat"],
        "forbidden_patterns": [], "since": None, "settled_on": None,
        "recorded_on": "2027-01-01",
    })
    codes = [v.code for v in validity.validate_output(tampered, output)]
    assert codes
    # Malformed safety policy is malformed input, never guessed.
    tampered = copy.deepcopy(document)
    tampered["safety"]["flare_policy"]["full_min_level"] = 3
    codes = [v.code for v in validity.validate_output(tampered, output)]
    assert "malformed_input" in codes
    tampered = copy.deepcopy(document)
    tampered["safety"]["flare_policy"]["back_region"] = "not_a_region"
    codes = [v.code for v in validity.validate_output(tampered, output)]
    assert "malformed_input" in codes
    tampered = copy.deepcopy(document)
    tampered["safety"]["load_ceiling"]["excluded_regions"] = ["not_a_region"]
    codes = [v.code for v in validity.validate_output(tampered, output)]
    assert "malformed_input" in codes

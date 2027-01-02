"""VBT wiring: attach a velocity target when the calibration is trustworthy, say so when not."""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import make_training

from strength_coach import settings_profile, workout
from strength_coach.features import vbt_analysis, vbt_calibration
from strength_coach.prescribe import build_prescription, engine, rust_export, rust_prescriber
from strength_coach.prescribe.models import PrescriptionItem
from strength_coach.rules import RuleContext
from strength_coach.store import db, importer, repositories
from strength_coach.web.server import prescription_dict

DATES = ("2024-01-04", "2024-01-11", "2024-01-18")
READINESS = {"sleep": 4, "energy": 4, "mood": 4, "soreness": 2, "stress": 3}
RUST_CLI = Path(__file__).resolve().parents[1] / "rust" / "target" / "release" / "resolver-cli"
REQUIRE_CLI = (
    os.environ.get("REQUIRE_RUST_CLI") == "1"
    or os.environ.get("CI") == "true"
)


def rows_with_velocity() -> list[dict]:
    rows = []
    for _day_index, day in enumerate(DATES):
        for set_index in range(4):
            rows.append({
                "Date": day,
                "Exercise": "Safety Squat Bar",
                "Weight_Used": "100",
                "RIR": "2",
                "Reps_Done": "3",
                "Avg_velocity": f"{0.34 + 0.01 * set_index:.6f}",
            })
    rows += [
        {"Date": "2024-01-01", "Exercise": "Competition Bench Press", "Weight_Used": "80",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-01", "Exercise": "Lateral Raise", "Weight_Used": "12.5",
         "RIR": "2", "Reps_Done": "10"},
    ]
    return rows


def rows_without_velocity() -> list[dict]:
    return [
        {"Date": "2024-01-01", "Exercise": "Safety Squat Bar", "Weight_Used": "100",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-01", "Exercise": "Competition Bench Press", "Weight_Used": "80",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-01", "Exercise": "Lateral Raise", "Weight_Used": "12.5",
         "RIR": "2", "Reps_Done": "10"},
    ]


@contextmanager
def store_with(rows):
    training = make_training(rows)
    store = db.Store(":memory:")
    try:
        importer.import_export(
            store.connection, training,
            training_sha256=importer.sha256_frame(training),
        )
        yield store
    finally:
        store.close()


def test_a_trustworthy_calibration_attaches_and_persists_a_target():
    with store_with(rows_with_velocity()) as store:
        conn = store.connection
        prescription = build_prescription(conn, for_date="2024-01-22", session_type="squat")
        squat = next(i for i in prescription.items if i.exercise_id == "ssb_squat")
        rows = [
            dict(row) for row in conn.execute(
                "SELECT * FROM vbt_calibration"
            )
        ]

    assert squat.velocity_target == pytest.approx(0.355, abs=0.01)
    assert squat.vbt_basis and "lift" in squat.vbt_basis
    assert len(prescription.calibration_ids) == 1
    assert prescription.notes["vbt"]["status"] == "available"
    assert prescription.notes["vbt"]["targets"] == 1
    assert len(rows) == 1

    target = squat.vbt
    assert target is not None
    assert target.target_mps == pytest.approx(squat.velocity_target)
    assert target.low_mps < target.target_mps < target.high_mps
    assert target.rep_count == 3
    assert (target.rir_low, target.rir_high) == (2, 3)
    assert target.scope == "lift"
    assert target.family == "squat"
    assert target.n_sets == 12
    assert target.n_sessions == 3
    assert target.method_version == vbt_calibration.METHOD_VERSION
    assert target.calibration_id == prescription.calibration_ids[0]
    assert target.source == "computed"

    row = rows[0]
    assert row["vbt_family"] == "squat"
    assert row["velocity_mad"] is not None
    assert row["source"] == "computed"

    stored = [value for value in prescription.as_rows() if value["exercise_id"] == "ssb_squat"][0]
    assert stored["velocity_target"] == pytest.approx(squat.velocity_target)
    assert stored["vbt_basis"] == squat.vbt_basis


def test_a_five_rep_set_is_compared_with_the_five_rep_target():
    with store_with(rows_with_two_rep_counts()) as store:
        prescription = build_prescription(
            store.connection, for_date="2024-01-22", session_type="squat",
        )
    plan = prescription_dict(prescription)
    item = next(value for value in plan["items"] if value["exercise_id"] == "ssb_squat")
    index = item["order_index"]
    rows = [
        {"set_id": 1, "set_index": 1, "exercise_id": "ssb_squat", "reps": 3, "rir": 2,
         "load_kg": 100, "velocity": 0.45, "prescription_item_index": index,
         "is_working_set": 1, "load_basis": "external", "flags": []},
        {"set_id": 2, "set_index": 2, "exercise_id": "ssb_squat", "reps": 5, "rir": 2,
         "load_kg": 100, "velocity": 0.37, "prescription_item_index": index,
         "is_working_set": 1, "load_basis": "external", "flags": []},
    ]
    result = vbt_analysis.completed({"workout_id": "w1", "plan": plan}, rows)

    assert item["vbt"]["median_mps"] is not None
    assert item["vbt"]["policy"]["load_extrapolation_fraction"] == pytest.approx(0.10)
    assert item["vbt"]["per_rep"][0]["rep_count"] == 5
    assert item["vbt"]["per_rep"][0]["median_mps"] is not None
    assert item["vbt"]["per_rep"][0]["policy"] == item["vbt"]["policy"]
    assert result["quality"]["comparable_sets"] == 2
    five = next(row for row in result["sets"] if row["reps"] == 5)
    assert five["comparable"] is True
    assert five["target_rep_count"] == 5
    assert five["target_mps"] == pytest.approx(0.375, abs=0.02)


def test_a_profile_vbt_policy_is_frozen_into_the_plan():
    with store_with(rows_with_velocity()) as store:
        settings_profile.save(
            store.connection,
            set_values={
                "vbt.window_days": 56,
                "vbt.load_extrapolation_fraction": 0.20,
            },
            effective_from="2024-01-22",
            reason="test policy",
        )
        prescription = build_prescription(
            store.connection, for_date="2024-01-22", session_type="squat",
        )
    plan = prescription_dict(prescription)
    item = next(value for value in plan["items"] if value.get("vbt"))
    assert plan["notes"]["vbt"]["window_days"] == 56
    assert item["vbt"]["policy"]["load_extrapolation_fraction"] == pytest.approx(0.20)
    assert item["vbt"]["policy"]["interpolated_rir_high"] == 4


def test_the_same_target_is_not_persisted_twice():
    with store_with(rows_with_velocity()) as store:
        conn = store.connection
        first = build_prescription(conn, for_date="2024-01-22", session_type="squat")
        second = build_prescription(conn, for_date="2024-01-22", session_type="squat")
        count = conn.execute("SELECT COUNT(*) AS c FROM vbt_calibration").fetchone()["c"]

    assert first.calibration_ids == second.calibration_ids
    assert count == 1


def rows_with_two_rep_counts() -> list[dict]:
    rows = []
    for day in DATES:
        for index in range(4):
            rows.append({
                "Date": day, "Exercise": "Safety Squat Bar", "Weight_Used": "100",
                "RIR": "2", "Reps_Done": "3", "Avg_velocity": f"{0.44 + 0.01 * index:.6f}",
            })
            rows.append({
                "Date": day, "Exercise": "Safety Squat Bar", "Weight_Used": "100",
                "RIR": "2", "Reps_Done": "5", "Avg_velocity": f"{0.36 + 0.01 * index:.6f}",
            })
    rows += [
        {"Date": "2024-01-01", "Exercise": "Competition Bench Press", "Weight_Used": "80",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-01", "Exercise": "Lateral Raise", "Weight_Used": "12.5",
         "RIR": "2", "Reps_Done": "10"},
    ]
    return rows


def test_a_rep_range_prescription_freezes_a_target_for_each_rep_count():
    # The squat template prescribes 3-5 reps. Freezing only the rep-3 target discarded every
    # 5-rep set as a rep mismatch even where rep 5 had its own calibration (DEC-VBT-11).
    with store_with(rows_with_two_rep_counts()) as store:
        conn = store.connection
        prescription = build_prescription(conn, for_date="2024-01-22", session_type="squat")
        squat = next(i for i in prescription.items if i.exercise_id == "ssb_squat")
        stored = conn.execute("SELECT COUNT(*) AS c FROM vbt_calibration").fetchone()["c"]

    assert squat.vbt is not None
    assert (squat.reps_low, squat.reps_high) == (3, 5)
    assert squat.vbt.rep_count == 3
    entries = {entry["rep_count"]: entry for entry in squat.vbt.per_rep}
    # Rep 4 has no calibration of its own and no pooled model (one load only), so it is
    # absent rather than borrowed from a neighbour.
    assert sorted(entries) == [5]
    assert entries[5]["target_mps"] == pytest.approx(0.375, abs=0.02)
    assert entries[5]["calibration_id"] in prescription.calibration_ids
    assert stored == 2


def _calibration_target(rep_count: int) -> vbt_calibration.CalibrationTarget:
    return vbt_calibration.CalibrationTarget(
        exercise_id="competition_squat",
        scope="lift",
        rep_count=rep_count,
        rir_band=(2, 3),
        velocity_median=0.40,
        velocity_low=0.36,
        velocity_high=0.44,
        n_sets=12,
        n_sessions=5,
        vbt_family="squat",
        fit_method="line",
        velocity_slope=-0.0005,
        velocity_intercept=0.50,
        velocity_rir_coef=0.0,
        velocity_residual_mad=0.02,
        load_min=100.0,
        load_max=200.0,
    )


def test_a_range_keeps_resolved_targets_when_its_lowest_rep_count_has_none():
    # A 1-3 prescription with no rep-1 target still has the athlete's rep-2 and rep-3
    # calibrations; the old primary lookup at reps_low dropped the entire range (DEC-VBT-16).
    item = PrescriptionItem(
        order_index=0,
        exercise_id="competition_squat",
        sets=3,
        reps_low=1,
        reps_high=3,
        load_kg=156.0,
        load_basis="external",
        rounding_increment_kg=2.5,
        rir_target=2,
        rest_s=180,
        essential=True,
    )
    calibration = vbt_calibration.CalibrationResult(
        targets=[_calibration_target(2), _calibration_target(3)],
        excluded={},
        params={},
        notes={
            ("competition_squat", 1): {
                "sets": 8, "sessions": 4, "needs_sets": 12, "needs_sessions": 3,
                "reason": "too_few_sets",
            },
        },
    )
    context = SimpleNamespace(sets=SimpleNamespace(empty=False), symptom_flare=False)
    pending = []
    items, ids, note = engine._attach_vbt_targets(
        context, (item,), "2026-12-20", "full",
        calibration=calibration, pending=pending,
    )
    out = items[0]
    assert out.vbt is not None
    assert out.vbt.rep_count == 2
    entries = {entry["rep_count"]: entry for entry in out.vbt.per_rep}
    assert sorted(entries) == [3]
    assert out.velocity_target == pytest.approx(out.vbt.target_mps)
    assert note["targets"] == 2
    assert len(pending) == 2
    assert [entry["rep_count"] for entry in out.vbt.unavailable] == [1]
    assert out.vbt.unavailable[0]["reason"] == "too_few_sets"


def test_without_enough_velocity_data_no_target_is_invented():
    with store_with(rows_without_velocity()) as store:
        prescription = build_prescription(store.connection, for_date="2024-01-22",
                                          session_type="squat")

    assert all(item.velocity_target is None for item in prescription.items)
    assert all(item.vbt is None for item in prescription.items)
    assert prescription.calibration_ids == ()
    assert prescription.notes["vbt"]["status"] == "unavailable"
    assert "12 clean sets" in prescription.notes["vbt"]["reason"]


def test_hex_bar_velocity_targets_are_issued():
    rows = []
    for day in ("2024-01-04", "2024-01-11", "2024-01-18"):
        for index in range(4):
            rows.append({
                "Date": day, "Exercise": "Trap Bar Deadlift", "Weight_Used": "180",
                "RIR": "2", "Reps_Done": "3",
                "Avg_velocity": f"{0.31 + 0.01 * index:.6f}",
            })
    rows += [
        {"Date": "2024-01-01", "Exercise": "Bench Press (narrow grip)",
         "Weight_Used": "70", "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-01", "Exercise": "Lateral Raise", "Weight_Used": "12.5",
         "RIR": "2", "Reps_Done": "10"},
        {"Date": "2024-01-01", "Exercise": "Split Squat", "Weight_Used": "30",
         "RIR": "3", "Reps_Done": "8"},
    ]
    with store_with(rows) as store:
        prescription = build_prescription(store.connection, for_date="2024-01-22",
                                          session_type="hinge")

    # The owner rejected the hex-bar exclusion: the lift is now eligible when its own
    # calibration is trustworthy, exactly like every other lift (DEC-VBT-06).
    trap_bar = next(i for i in prescription.items if i.exercise_id == "trap_bar_deadlift")
    assert trap_bar.velocity_target == 0.325
    assert trap_bar.vbt is not None
    assert trap_bar.vbt.rep_count == 3
    assert trap_bar.vbt.scope == "lift"
    assert prescription.notes["vbt"]["withheld"] == []


def test_structured_metadata_survives_workout_start_and_retrieval():
    with store_with(rows_with_velocity()) as store:
        conn = store.connection
        prescription = build_prescription(
            conn, for_date="2024-01-22", session_type="squat",
        )
        plan = prescription_dict(prescription)
        item = next(
            value for value in plan["items"] if value["exercise_id"] == "ssb_squat"
        )
        started = workout.start(
            conn, for_date="2024-01-22", plan=plan,
        )
        stored = workout.get(conn, started["workout_id"])

    stored_item = next(
        value for value in stored["plan"]["items"]
        if value["exercise_id"] == "ssb_squat"
    )
    assert item["vbt"]["calibration_id"] is not None
    assert stored_item["vbt"] == item["vbt"]
    assert stored_item["velocity_target"] == item["velocity_target"]


@pytest.mark.python_paths
def test_historical_target_stays_frozen_after_later_recalibration(monkeypatch):
    with store_with(rows_with_velocity()) as store:
        conn = store.connection
        first = build_prescription(
            conn, for_date="2024-01-22", session_type="squat",
        )
        first_plan = prescription_dict(first)
        first_item = next(
            value for value in first_plan["items"]
            if value["exercise_id"] == "ssb_squat"
        )
        started = workout.start(
            conn, for_date="2024-01-22", plan=first_plan,
        )

        replacement = vbt_calibration.CalibrationTarget(
            exercise_id="ssb_squat", scope="lift", rep_count=3, rir_band=(2, 3),
            velocity_median=0.41, velocity_low=0.39, velocity_high=0.43,
            n_sets=17, n_sessions=4, velocity_mad=0.01, vbt_family="squat",
            method_version=vbt_calibration.METHOD_VERSION,
            params={"k": 2.0},
        )
        monkeypatch.setattr(
            vbt_calibration, "calibrate",
            lambda sets, **_kwargs: vbt_calibration.CalibrationResult(
                targets=[replacement], excluded={}, params=replacement.params,
            ),
        )
        # The result cache assumes the build code is fixed. This monkeypatch simulates a
        # recalibration without changing the document, so clear the entry before rebuilding.
        engine.clear_prescription_cache()
        second = build_prescription(
            conn, for_date="2024-01-22", session_type="squat",
        )
        second_item = next(
            value for value in prescription_dict(second)["items"]
            if value["exercise_id"] == "ssb_squat"
        )
        frozen = workout.get(conn, started["workout_id"])

    frozen_item = next(
        value for value in frozen["plan"]["items"]
        if value["exercise_id"] == "ssb_squat"
    )
    assert first_item["vbt"]["target_mps"] == pytest.approx(0.355, abs=0.01)
    assert frozen_item["vbt"] == first_item["vbt"]
    assert second_item["vbt"]["target_mps"] == 0.41
    assert frozen_item["vbt"]["calibration_id"] != second_item["vbt"]["calibration_id"]


def test_a_legacy_plan_item_without_structured_metadata_is_not_backfilled():
    plan = {
        "for_date": "2024-01-23",
        "session_type": "squat",
        "items": [{
            "exercise_id": "ssb_squat", "sets": 3, "reps_low": 3, "reps_high": 3,
            "load_kg": 100, "rir_target": 2, "essential": True, "refs": [],
            "velocity_target": 0.35, "vbt_basis": "lift · 12 sets/3 sessions",
        }],
    }
    store = db.Store(":memory:")
    try:
        started = workout.start(
            store.connection, for_date="2024-01-23", plan=plan,
        )
        stored = workout.get(store.connection, started["workout_id"])
    finally:
        store.close()
    item = stored["plan"]["items"][0]
    assert item["velocity_target"] == 0.35
    assert item.get("vbt") is None


def test_calibration_ids_distinguish_lift_and_family_scope():
    from strength_coach.prescribe import engine

    base = {
        "exercise_id": "ssb_squat", "rep_count": 3, "rir_band": (2, 3),
        "velocity_median": 0.40, "velocity_low": 0.38, "velocity_high": 0.42,
        "n_sets": 18, "n_sessions": 3, "velocity_mad": 0.01,
        "vbt_family": "squat", "method_version": vbt_calibration.METHOD_VERSION,
        "params": {"k": 2.0},
    }
    store = db.Store(":memory:")
    try:
        conn = store.connection
        lift_id = engine.persist_calibration(
            conn,
            vbt_calibration.CalibrationTarget(**base, scope="lift"),
            "2024-01-22",
        )
        family_id = engine.persist_calibration(
            conn,
            vbt_calibration.CalibrationTarget(**base, scope="family"),
            "2024-01-22",
        )
        rows = [dict(row) for row in conn.execute(
            "SELECT calibration_id, scope, vbt_family, velocity_mad FROM vbt_calibration "
            "ORDER BY calibration_id"
        )]
    finally:
        store.close()
    assert lift_id != family_id
    assert {row["scope"] for row in rows} == {"lift", "family"}
    assert {row["vbt_family"] for row in rows} == {"squat"}
    assert all(row["velocity_mad"] == 0.01 for row in rows)


@pytest.mark.python_paths
def test_family_scope_metadata_reaches_the_plan_item(monkeypatch):
    with store_with(rows_with_velocity()) as store:
        conn = store.connection
        family_target = vbt_calibration.CalibrationTarget(
            exercise_id="ssb_squat", scope="family", rep_count=3, rir_band=(2, 3),
            velocity_median=0.40, velocity_low=0.37, velocity_high=0.43,
            n_sets=24, n_sessions=4, velocity_mad=0.015, vbt_family="squat",
            method_version=vbt_calibration.METHOD_VERSION, params={"k": 2.0},
        )
        monkeypatch.setattr(
            vbt_calibration, "calibrate",
            lambda sets, **_kwargs: vbt_calibration.CalibrationResult(
                targets=[family_target], excluded={}, params=family_target.params,
            ),
        )
        prescription = build_prescription(
            conn, for_date="2024-01-22", session_type="squat",
        )
        payload = prescription_dict(prescription)
        item = next(
            value for value in payload["items"] if value["exercise_id"] == "ssb_squat"
        )
        row = conn.execute(
            "SELECT scope, vbt_family FROM vbt_calibration WHERE calibration_id = ?",
            (item["vbt"]["calibration_id"],),
        ).fetchone()

    assert item["vbt"]["scope"] == "family"
    assert item["vbt"]["family"] == "squat"
    assert row["scope"] == "family"
    assert row["vbt_family"] == "squat"


def test_a_build_with_a_shared_sink_writes_nothing():
    """The core reports calibration rows; only the outermost caller writes them.

    Candidate evaluations return their targets and the resolver merges them after the search,
    so no candidate may write mid-search. The prescription still cites the ids it computed.
    """
    from strength_coach.prescribe import engine

    sink: list = []
    with store_with(rows_with_velocity()) as store:
        conn = store.connection
        prescription = build_prescription(
            conn, for_date="2024-01-22", session_type="squat", pending=sink,
        )
        written = conn.execute("SELECT COUNT(*) FROM vbt_calibration").fetchone()[0]
        squat = next(i for i in prescription.items if i.exercise_id == "ssb_squat")

    assert prescription.calibration_ids
    assert squat.vbt is not None
    assert squat.vbt.calibration_id == prescription.calibration_ids[0]
    assert len(sink) == 1
    assert written == 0

    with store_with(rows_with_velocity()) as store:
        conn = store.connection
        ids = [engine.persist_calibration(conn, target, "2024-01-22") for target in sink]
        # Persisting twice is idempotent: the id is content-addressed.
        again = [engine.persist_calibration(conn, target, "2024-01-22") for target in sink]
        written = conn.execute("SELECT COUNT(*) FROM vbt_calibration").fetchone()[0]
    assert ids == again == list(prescription.calibration_ids)
    assert written == 1


def test_an_evaluation_returns_targets_instead_of_sharing_the_sink() -> None:
    """An evaluation keeps its own calibration targets and leaves the caller's sink alone."""
    from strength_coach.prescribe import evaluator, templates

    base = templates.SessionTemplate.load("squat")
    pool_map = {slot.id: [slot.default_exercise] for slot in base.slots}
    skip = {alt for _group, alts in base.choose_one for alt in alts[1:]}
    assignment = {
        slot.id: slot.default_exercise for slot in base.slots if slot.id not in skip
    }
    shared: list = []
    with store_with(rows_with_velocity()) as store:
        result = evaluator.evaluate_assignment(
            store.connection,
            for_date="2024-01-22",
            base_template=base,
            assignment=assignment,
            candidate_pools=pool_map,
            inputs=evaluator.EvaluationInputs(pending=shared),
        )
    assert shared == []
    assert result.calibration_targets


def test_the_calibration_row_describes_the_target_the_core_cited():
    """The row the adapter writes is derived from the same target that produced the id."""
    from strength_coach.prescribe import engine

    target = vbt_calibration.CalibrationTarget(
        exercise_id="ssb_squat", rep_count=3, rir_band=(2, 3),
        velocity_median=0.40, velocity_low=0.38, velocity_high=0.42,
        n_sets=18, n_sessions=3, velocity_mad=0.01, vbt_family="squat",
        method_version=vbt_calibration.METHOD_VERSION, params={"k": 2.0}, scope="lift",
    )
    row = engine.calibration_row(target, "2024-01-22")
    assert row["exercise_id"] == "ssb_squat"
    assert row["scope"] == "lift"
    assert engine.calibration_id_for(target, "2024-01-22") != engine.calibration_id_for(
        target, "2024-01-23"
    )


def test_a_single_rep_range_returns_an_empty_per_rep_pair() -> None:
    """A single-rep range has the leading target only, and nothing unavailable."""
    item = SimpleNamespace(
        reps_low=5, reps_high=5, exercise_id="ssb_squat", load_kg=None, rir_target=2,
    )
    target = SimpleNamespace(
        velocity_median=0.5, velocity_low=0.4, velocity_high=0.6, fit_method="median",
        median_rir_matched=True,
    )
    result = SimpleNamespace(lookup=lambda exercise_id, reps: target, notes={})
    choice = engine._choose_vbt(result, item, ())
    assert choice.picks == ((target, 0.5, 0.4, 0.6, "median"),)
    assert choice.unavailable == ()


@pytest.mark.skipif(
    not RUST_CLI.exists() and not REQUIRE_CLI,
    reason="release resolver-cli not built (cargo build --release in rust/)",
)
def test_rust_vbt_calibration_matches_python_and_drives_the_plan() -> None:
    with store_with(rows_with_velocity()) as store:
        conn = store.connection
        repositories.append_athlete_profile(
            conn, effective_from="2024-01-01", max_session_minutes=180,
        )
        document = rust_export.build_vbt_document(
            conn, for_date="2024-01-22",
        )
        payload = rust_prescriber.run_rust_vbt_cli(str(RUST_CLI), 30, document)
        rust_result = rust_prescriber.vbt_result_from_calibration(
            payload.get("vbt") or {}
        )
        context = RuleContext.from_store(conn, end="2024-01-22")
        resolved = settings_profile.feature_settings(conn, "2024-01-22")
        python_result = vbt_calibration.calibrate_recent(
            context.sets,
            "2024-01-22",
            window_days=resolved.vbt.window_days,
            params=resolved.vbt.calibration_params(),
        )

        def summary(result):
            return {
                (target.exercise_id, target.rep_count, target.scope): (
                    target.velocity_median,
                    target.velocity_low,
                    target.velocity_high,
                    target.n_sets,
                    target.n_sessions,
                    target.velocity_mad,
                    target.fit_method,
                    target.velocity_slope,
                    target.velocity_r2,
                    target.fit_quality,
                    target.median_rir_matched,
                    target.window_start,
                    target.rir_band,
                )
                for target in result.targets
            }

        assert summary(rust_result) == summary(python_result)
        settings_profile.save(
            conn,
            set_values={
                "rust_resolver.enabled": True,
                "rust_resolver.cli_path": str(RUST_CLI),
                "rust_resolver.seed_override": 42,
            },
            effective_from="2000-01-01",
        )
        plan = build_prescription(
            conn, for_date="2024-01-22", session_type="squat",
        )
        squat = next(item for item in plan.items if item.exercise_id == "ssb_squat")
        assert squat.vbt is not None
        assert squat.velocity_target == pytest.approx(0.355, abs=0.01)
        python_target = python_result.lookup("ssb_squat", int(squat.vbt.rep_count))
        assert python_target is not None
        assert squat.vbt.calibration_id == engine.calibration_id_for(
            python_target, "2024-01-22"
        )

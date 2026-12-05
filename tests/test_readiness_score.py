"""Readiness score: global, category, overrides and the required-before-workout gate."""

from __future__ import annotations

import datetime as dt
from contextlib import contextmanager

import pytest
from conftest import make_readiness, make_training

from strength_coach import cli
from strength_coach.domain import e1rm as e1rm_mod
from strength_coach.features import readiness as readiness_feature
from strength_coach.features import readiness_registry, readiness_score
from strength_coach.prescribe import build_prescription, loads
from strength_coach.store import db, hrv_recovery, importer, repositories

TODAY = dt.date.today().isoformat()
ROWS = [
    {"Date": TODAY, "Exercise": "Safety Squat Bar", "Weight_Used": "100",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": TODAY, "Exercise": "Competition Bench Press", "Weight_Used": "80",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": TODAY, "Exercise": "Bench Press (narrow grip)", "Weight_Used": "80",
     "RIR": "2", "Reps_Done": "5"},
]


@contextmanager
def store_with(readiness_rows=None, rows=ROWS):
    training = make_training(rows)
    readiness = make_readiness(readiness_rows or [{"Date": rows[0]["Date"]}])
    store = db.Store(":memory:")
    try:
        importer.import_export(
            store.connection, training, readiness,
            training_sha256=importer.sha256_frame(training),
            readiness_sha256=importer.sha256_frame(readiness),
        )
        # Readiness HRV comes from the recovery series, not from an imported readiness row.
        store.connection.execute(
            "INSERT OR IGNORE INTO ios_device (device_id, label, token_hash, created_at) "
            "VALUES (?, ?, ?, ?)",
            ("test-device", "test", "hash", "2024-01-01T00:00:00+00:00"),
        )
        nights = []
        for row in readiness.to_dict("records"):
            try:
                value = float(row.get("HRV") or 0)
            except (TypeError, ValueError):
                continue
            if value <= 0:
                continue
            nights.append({
                "sample_id": f"recovery-{row['Date']}",
                "on_date": row["Date"],
                "value": value,
                "sample_at": f"{row['Date']}T07:00:00+00:00",
                "source_name": "Apple Watch",
                "source_class": "apple_watch",
                "sample_count": 3,
            })
        if nights:
            hrv_recovery.record_samples(
                store.connection, device_id="test-device", samples=nights,
                imported_at="2024-01-01T00:00:00+00:00",
            )
        yield store
    finally:
        store.close()


def item(prescription, exercise_id):
    return next(i for i in prescription.items if i.exercise_id == exercise_id)


def test_all_fours_is_neutral_and_does_not_reduce_loads():
    with store_with() as store:
        assessment = readiness_score.compute(store.connection, TODAY)
        prescription = build_prescription(store.connection, for_date=TODAY, session_type="squat")

    assert assessment.status == "ready"
    assert assessment.score == 0.8
    assert item(prescription, "ssb_squat").load_kg == 105.5
    assert prescription.fallback_level == "full"


def test_partial_fields_cannot_form_a_score():
    with store_with() as store:
        store.connection.execute("DELETE FROM readiness_day")
        readiness_feature.record_manual(
            store.connection, TODAY, {"sleep": 2, "energy": 4}
        )
        assessment = readiness_score.compute(store.connection, TODAY)
        prescription = build_prescription(store.connection, for_date=TODAY, session_type="squat")

    assert assessment.status == "insufficient"
    assert assessment.score is None
    assert prescription.fallback_level == "fatigue_reduced"       # old sleep/energy floor
    assert any("readiness insufficient" in warning for warning in prescription.warnings)


def test_global_override_wins_and_changes_the_load():
    with store_with() as store:
        repositories.append_readiness_override(
            store.connection, effective_on=TODAY, value=0.50,
            reason="felt worse than the form suggested",
        )
        assessment = readiness_score.compute(store.connection, TODAY)
        prescription = build_prescription(store.connection, for_date=TODAY, session_type="squat")

    assert assessment.score == 0.50
    assert item(prescription, "ssb_squat").load_kg < 105.5
    refs = item(prescription, "ssb_squat").rationale_refs
    assert any(ref.startswith("readiness_override:") for ref in refs)


def test_global_override_applies_when_no_score_can_be_formed():
    with store_with() as store:
        store.connection.execute("DELETE FROM readiness_day")
        readiness_feature.record_manual(store.connection, TODAY, {"sleep": 4, "energy": 4})
        repositories.append_readiness_override(
            store.connection, effective_on=TODAY, value=0.50,
            reason="felt worse than the partial form says",
        )
        assessment = readiness_score.compute(store.connection, TODAY)
        prescription = build_prescription(store.connection, for_date=TODAY, session_type="squat")

    assert assessment.status == "insufficient"
    assert assessment.score is None
    assert assessment.override is not None and assessment.override["value"] == 0.50
    assert item(prescription, "ssb_squat").load_kg < 105.5
    assert item(prescription, "bench_press_narrow").load_kg < 84.5


def test_override_applies_on_a_day_with_no_readiness_entry():
    with store_with() as store:
        store.connection.execute("DELETE FROM readiness_day")
        repositories.append_readiness_override(
            store.connection, effective_on=TODAY, value=0.50,
            reason="no form today",
        )
        assessment = readiness_score.compute(store.connection, TODAY)
        prescription = build_prescription(store.connection, for_date=TODAY, session_type="squat")

    assert assessment.status == "unknown"
    assert assessment.score is None
    assert item(prescription, "ssb_squat").load_kg < 105.5


def test_a_partial_day_without_an_override_changes_nothing():
    """Guard: the override path must not become a way to apply an injury ceiling on partial days."""
    with store_with() as store:
        store.connection.execute("DELETE FROM readiness_day")
        readiness_feature.record_manual(store.connection, TODAY, {"sleep": 4, "energy": 4})
        assessment = readiness_score.compute(store.connection, TODAY)
        prescription = build_prescription(store.connection, for_date=TODAY, session_type="squat")

    assert assessment.status == "insufficient"
    assert assessment.override is None
    assert item(prescription, "ssb_squat").load_kg == 105.5
    assert prescription.fallback_level == "full"


def test_injury_ceiling_caps_a_high_score():
    # A non-back region: the low back is owned by MOD-BACK-001 and excluded from the ceiling.
    with store_with() as store:
        conn = store.connection
        repositories.append_symptom(
            conn, logged_on=TODAY, timing="pre_session", region="knee",
            level=2, settled_within_48h=0,
        )
        assessment = readiness_score.compute(conn, TODAY)
        prescription = build_prescription(conn, for_date=TODAY, session_type="squat")

    assert assessment.score == 0.8
    assert item(prescription, "ssb_squat").load_kg < 105.5


def test_a_clean_reading_does_not_cap_load():
    # Amendment to DEC-INJURY-04: monitoring is advisory. A level-0 reading must not lower a
    # linked lift, or honest logging would reduce training for the next 28 days.
    with store_with() as store:
        bare = build_prescription(store.connection, for_date=TODAY, session_type="squat")
    with store_with() as store:
        conn = store.connection
        repositories.append_symptom(
            conn, logged_on=TODAY, timing="pre_session", region="knee", level=0,
        )
        logged = build_prescription(conn, for_date=TODAY, session_type="squat")
        ceiling = readiness_score.injury_ceiling(conn, TODAY, "ssb_squat")

    assert ceiling == 1.0
    assert item(logged, "ssb_squat").load_kg == item(bare, "ssb_squat").load_kg
    assert any("being monitored" in w for w in logged.warnings)
    assert not any("injury ceiling applied" in w for w in logged.warnings)


def test_injury_ceiling_applies_without_a_readiness_score():
    # DEC-INJURY-04: a flaring region caps its lifts even on a day that cannot form a score.
    with store_with() as store:
        conn = store.connection
        conn.execute("DELETE FROM readiness_day")
        repositories.append_symptom(
            conn, logged_on=TODAY, timing="pre_session", region="knee",
            level=2, settled_within_48h=0,
        )
        assessment = readiness_score.compute(conn, TODAY)
        prescription = build_prescription(conn, for_date=TODAY, session_type="squat")

    assert assessment.score is None
    assert item(prescription, "ssb_squat").load_kg < 105.5
    assert any("injury ceiling applied" in w for w in prescription.warnings)
    assert not any("readiness score" in w for w in prescription.warnings)


def test_cli_requires_readiness_for_today(tmp_path):
    path = tmp_path / "coach.db"
    store = db.Store(path)
    training = make_training(ROWS)
    readiness = make_readiness([{"Date": TODAY}])
    importer.import_export(
        store.connection, training, readiness,
        training_sha256=importer.sha256_frame(training),
        readiness_sha256=importer.sha256_frame(readiness),
    )
    store.connection.execute("DELETE FROM readiness_day")
    store.close()

    assert cli.main(["--db", str(path), "run", "--date", TODAY, "--session-type", "squat"]) == 2

    assert cli.main(["--db", str(path), "readiness", "set", "--date", TODAY,
                     "--sleep", "4", "--energy", "4", "--mood", "4",
                     "--soreness", "4", "--stress", "4"]) == 0
    assert cli.main(["--db", str(path), "run", "--date", TODAY, "--session-type", "squat"]) == 0


def test_legacy_fields_are_not_manual_inputs():
    with store_with() as store:
        try:
            readiness_feature.record_manual(
                store.connection, TODAY, {"squat_readiness": 3}
            )
        except ValueError as exc:
            assert "legacy calibration label" in str(exc)
        else:
            raise AssertionError("legacy field was accepted as input")

def test_calibration_report_runs_on_labels():
    rows = []
    readiness = []
    start = dt.date(2024, 1, 1)
    for offset in range(30):
        day = (start + dt.timedelta(days=offset)).isoformat()
        rows.append({"Date": day, "Exercise": "Safety Squat Bar", "Weight_Used": "100",
                     "RIR": "2", "Reps_Done": "5"})
        readiness.append({"Date": day, "Sleep": "4", "Energy": "4", "Mood": "4",
                          "Stress": "4", "Soreness": "4", "Squat_Readiness": "4",
                          "Bench_Readiness": "4", "Deadlift_Readiness": "4"})
    with store_with(rows=rows, readiness_rows=readiness) as store:
        from strength_coach.features import readiness_calibration

        text = readiness_calibration.report(store.connection, minimum=10)
    assert "MIMICRY" in text.upper()
    assert "squat_readiness" in text

def test_combined_readiness_and_gap_reduction_is_capped():
    rows = [{"Date": "2024-01-01", "Exercise": "Safety Squat Bar", "Weight_Used": "100",
             "RIR": "2", "Reps_Done": "5"}]
    with store_with(rows=rows) as store:
        conn = store.connection
        readiness_feature.record_manual(
            conn, "2024-03-01",
            {"sleep": 1, "energy": 1, "mood": 1, "stress": 1, "soreness": 1},
        )
        prescription = build_prescription(conn, for_date="2024-03-01", session_type="squat")

    squat = item(prescription, "ssb_squat")
    # 105.5 * 0.80, then re-solved at the bumped RIR (DEC-READINESS-18).
    assert squat.load_kg == 79.5
    assert any("capped at 20%" in warning for warning in prescription.warnings)

def _readiness_with_history(history_values, current):
    from datetime import date, timedelta
    today = date.fromisoformat(TODAY)
    rows = []
    for offset, values in history_values:
        rows.append({"Date": (today - timedelta(days=offset)).isoformat(), **values})
    rows.append({"Date": TODAY, **current})
    return rows


def test_hrv_and_rhr_need_a_baseline():
    rows = _readiness_with_history(
        [], {"Sleep": "4", "Energy": "4", "Mood": "4", "Stress": "4", "Soreness": "4",
             "HRV": "80", "RHR": "50"},
    )
    with store_with(readiness_rows=rows) as store:
        assessment = readiness_score.compute(store.connection, TODAY)

    assert assessment.status == "ready"
    assert assessment.score == 0.8
    assert not any(c.field in {"hrv_ms", "rhr_bpm"} for c in assessment.components)
    assert "baseline 0/7" in assessment.basis


def test_hrv_and_rhr_move_the_score_only_with_a_baseline():
    baseline = [(d, {"HRV": "60", "RHR": "60"}) for d in range(1, 8)]
    good = _readiness_with_history(
        baseline, {"Sleep": "4", "Energy": "4", "Mood": "4", "Stress": "4",
                   "Soreness": "4", "HRV": "90", "RHR": "45"},
    )
    bad = _readiness_with_history(
        baseline, {"Sleep": "4", "Energy": "4", "Mood": "4", "Stress": "4",
                   "Soreness": "4", "HRV": "30", "RHR": "90"},
    )
    with store_with(readiness_rows=good) as store:
        high = readiness_score.compute(store.connection, TODAY)
    with store_with(readiness_rows=bad) as store:
        low = readiness_score.compute(store.connection, TODAY)

    assert high.score > 0.8
    assert low.score < 0.8
    assert any(c.field == "hrv_ms" for c in high.components)
    assert any(c.field == "rhr_bpm" for c in high.components)


def test_optional_wearable_score_is_low_weight_and_a_global_override_still_wins():
    with store_with() as store:
        plain = readiness_score.compute(store.connection, TODAY)
    rows = _readiness_with_history([], {
        "Sleep": "4", "Energy": "4", "Mood": "4", "Stress": "4", "Soreness": "4",
        "Wearable_Score": "100",
    })
    with store_with(readiness_rows=rows) as store:
        perfect = readiness_score.compute(store.connection, TODAY)
    low_rows = _readiness_with_history([], {
        "Sleep": "4", "Energy": "4", "Mood": "4", "Stress": "4", "Soreness": "4",
        "Wearable_Score": "0",
    })
    with store_with(readiness_rows=low_rows) as store:
        zero = readiness_score.compute(store.connection, TODAY)
        repositories.append_readiness_override(
            store.connection, effective_on=TODAY, value=0.50,
            reason="manual override",
        )
        overridden = readiness_score.compute(store.connection, TODAY)

    assert plain.score == 0.8
    assert perfect.score == pytest.approx(0.82)
    assert zero.score == pytest.approx(0.72)
    assert overridden.score == 0.50


def test_wearable_score_rejects_out_of_range():
    with store_with() as store:
        try:
            readiness_feature.record_manual(store.connection, TODAY, {"wearable_score": 101})
        except ValueError as exc:
            assert "0 to 100" in str(exc)
        else:
            raise AssertionError("wearable score >100 was accepted")

def test_registry_edit_overrides_baseline_and_weights():
    baseline = [(d, {"HRV": "60", "RHR": "60"}) for d in range(1, 8)]
    rows = _readiness_with_history(
        baseline, {"Sleep": "4", "Energy": "4", "Mood": "4", "Stress": "4",
                   "Soreness": "4", "HRV": "90", "RHR": "45"},
    )
    with store_with(readiness_rows=rows) as store:
        conn = store.connection
        default = readiness_score.compute(conn, TODAY)
        payload = readiness_registry.load(conn, TODAY).to_payload()
        metrics = {metric["key"]: metric for metric in payload["metrics"]}
        for key in ("hrv_ms", "rhr_bpm"):
            metrics[key].update({"weight": 1.0, "baseline_days": 14, "slope": 0.25})
        readiness_registry.save(conn, payload, effective_from=TODAY, note="test")
        configured = readiness_score.compute(conn, TODAY)

    assert configured.score != default.score
    assert any(c.weight == 1.0 for c in configured.components if c.field == "hrv_ms")


def test_baseline_shadow_report_does_not_apply_a_baseline():
    baseline = [(d, {"HRV": str(60 + d), "RHR": str(60 - d)}) for d in range(1, 10)]
    rows = _readiness_with_history(
        baseline, {"Sleep": "4", "Energy": "4", "Mood": "4", "Stress": "4",
                   "Soreness": "4", "HRV": "80", "RHR": "50"},
    )
    with store_with(readiness_rows=rows) as store:
        before = readiness_score.compute(store.connection, TODAY).score
        from strength_coach.features import readiness_baseline

        report = readiness_baseline.report(store.connection, TODAY)
        after = readiness_score.compute(store.connection, TODAY).score

    assert "SHADOW BASELINE" in report
    assert "No prescription uses" in report
    assert before == after


def test_the_legacy_composite_config_and_columns_are_gone():
    # Task 4: the never-written imported-composite path was removed, not merely left disabled.
    with store_with() as store:
        config = readiness_feature.ReadinessConfig.load()
        columns = {
            row[1] for row in store.connection.execute("PRAGMA table_info(readiness_day)")
        }
        assessment = readiness_score.compute(store.connection, TODAY)
    assert not hasattr(config, "composite_enabled")
    assert "composite_enabled" not in readiness_feature.as_dict(config)
    assert "composite" not in columns
    assert "composite_basis" not in columns
    assert assessment.status == "ready"
    assert assessment.score == pytest.approx(0.8)


def test_readiness_rir_bump_re_solves_the_load_at_the_bumped_rir():
    low_rows = [{
        "Date": TODAY, "Sleep": "1", "Energy": "1", "Mood": "1",
        "Stress": "1", "Soreness": "1",
    }]
    with store_with() as store:
        neutral = build_prescription(
            store.connection, for_date=TODAY, session_type="squat",
        )
    with store_with(readiness_rows=low_rows) as store:
        reduced = build_prescription(
            store.connection, for_date=TODAY, session_type="squat",
        )

    base = item(neutral, "ssb_squat")
    low = item(reduced, "ssb_squat")
    assert low.rir_target > base.rir_target
    assert low.load_factor < 1.0
    base_e1rm = e1rm_mod.epley_rir_adjusted(
        base.load_kg, base.reps_low, base.rir_target,
    )
    expected = loads.solve_load(
        base_e1rm * low.load_factor,
        low.reps_low,
        low.rir_target,
        low.rounding_increment_kg,
    )
    assert low.load_kg == expected
    assert low.load_kg != loads.round_down(
        base.load_kg * low.load_factor, low.rounding_increment_kg,
    )


def test_compute_series_is_bit_exact_with_per_day_compute():
    """The batch prefetch must slice to exactly the rows each day would have read."""
    base = dt.date.fromisoformat(TODAY) - dt.timedelta(days=40)
    readiness_rows = []
    for offset in range(41):
        day = (base + dt.timedelta(days=offset)).isoformat()
        readiness_rows.append({
            "Date": day, "Sleep": str(3 + offset % 2), "Soreness": "2",
            "Stress": "2", "HRV": str(55 + offset % 7), "RHR": str(50 + offset % 3),
        })
    days = [(base + dt.timedelta(days=offset)).isoformat() for offset in range(35, 41)]
    with store_with(readiness_rows=readiness_rows) as store:
        conn = store.connection
        expected = [readiness_score.compute(conn, day).as_dict() for day in days]
        actual = [item.as_dict() for item in readiness_score.compute_series(conn, days)]
        assert actual == expected
        assert readiness_score.compute_series(conn, []) == []
        fields = {component.field for component in readiness_score.compute(conn, days[-1]).components}
        assert {"hrv_ms", "rhr_bpm"} & fields



def test_compute_series_reads_metric_definition_once():
    """A series loads metric_definition once, not once per day."""
    base = dt.date.fromisoformat(TODAY) - dt.timedelta(days=6)
    readiness_rows = [
        {"Date": (base + dt.timedelta(days=offset)).isoformat(),
         "Sleep": "4", "Soreness": "2", "Stress": "2", "HRV": "60", "RHR": "50"}
        for offset in range(7)
    ]
    days = [(base + dt.timedelta(days=offset)).isoformat() for offset in range(7)]
    with store_with(readiness_rows=readiness_rows) as store:
        seen = []
        store.connection.set_trace_callback(seen.append)
        try:
            readiness_score.compute_series(store.connection, days)
        finally:
            store.connection.set_trace_callback(None)
    assert sum("FROM metric_definition" in statement for statement in seen) == 1



def test_compute_series_reads_each_daily_input_once():
    """A series prefetches the daily rows, contexts, overrides and registry rows."""
    base = dt.date.fromisoformat(TODAY) - dt.timedelta(days=6)
    readiness_rows = [
        {"Date": (base + dt.timedelta(days=offset)).isoformat(),
         "Sleep": "4", "Soreness": "2", "Stress": "2", "HRV": "60", "RHR": "50"}
        for offset in range(7)
    ]
    days = [(base + dt.timedelta(days=offset)).isoformat() for offset in range(7)]
    with store_with(readiness_rows=readiness_rows) as store:
        seen = []
        store.connection.set_trace_callback(seen.append)
        try:
            readiness_score.compute_series(store.connection, days)
        finally:
            store.connection.set_trace_callback(None)
    # One merged read for the days and one for the baseline window, never one per day.
    assert sum("FROM readiness_day" in statement for statement in seen) == 2
    assert sum("FROM readiness_context" in statement for statement in seen) == 1
    assert sum("FROM readiness_override" in statement for statement in seen) == 1
    assert sum("FROM readiness_registry" in statement for statement in seen) <= 2


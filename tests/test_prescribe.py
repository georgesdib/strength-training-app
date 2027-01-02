"""The deterministic prescription engine.

The acceptance criterion (V0-SCOPE §4.4) is executability: every load is a real multiple of an
available increment, every main-lift RIR is inside its window, no erector work on the hinge
day, and the weekly spinal cost stays inside the cap. These tests pin that, plus the two
honesty rules: no look-ahead, and no invented load when the e1RM is missing.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace

import pytest
import yaml
from conftest import make_training

from strength_coach import settings_profile
from strength_coach.domain import e1rm as e1rm_mod
from strength_coach.prescribe import (
    SessionTemplate,
    TemplateError,
    Thresholds,
    build_prescription,
    loads,
    validate_references,
)
from strength_coach.prescribe import (
    warmup as warmup_mod,
)
from strength_coach.rules import RuleContext
from strength_coach.store import db, importer


@contextmanager
def store_with(rows):
    training = make_training(rows)
    store = db.Store(":memory:")
    try:
        importer.import_export(
            store.connection,
            training,
            training_sha256=importer.sha256_frame(training),
        )
        from strength_coach.store import repositories

        repositories.append_athlete_profile(
            store.connection,
            effective_from="2000-01-01",
            sessions_per_week_target=3,
            max_session_minutes=120,
        )
        # These tests pin the fixed-template path; the resolver is now on by default.
        settings_profile.save(
            store.connection,
            set_values={"resolver.enabled": False},
            effective_from="2000-01-01",
        )
        yield store
    finally:
        store.close()


def week_sessions(*dates: str, exercise: str = "Trap Bar Deadlift", reps: str = "5"):
    return [
        {"Date": date, "Exercise": exercise, "Weight_Used": "150", "RIR": "2", "Reps_Done": reps}
        for date in dates
    ]


BASE_HISTORY = [
    {"Date": "2024-01-01", "Exercise": "Trap Bar Deadlift", "Weight_Used": "150", "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-01-01", "Exercise": "Bench Press (narrow grip)", "Weight_Used": "90", "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-01-01", "Exercise": "Lateral Raise", "Weight_Used": "12.5", "RIR": "2", "Reps_Done": "10"},
    {"Date": "2024-01-01", "Exercise": "Split Squat", "Weight_Used": "30", "RIR": "3", "Reps_Done": "8"},
    {"Date": "2024-01-01", "Exercise": "Pull-ups (wide grip)", "Weight_Used": "0", "RIR": "2", "Reps_Done": "8"},
    {"Date": "2024-01-01", "Exercise": "Dumbbell Row", "Weight_Used": "30", "RIR": "2", "Reps_Done": "10"},
    # DEC-KNEEFLEX-01: the knee-flexion accessory needs history or the session is not executable.
    {"Date": "2024-01-01", "Exercise": "Lying Leg Curls", "Weight_Used": "30", "RIR": "2", "Reps_Done": "10"},
    {"Date": "2024-01-01", "Exercise": "Seated Cable Leg Curl", "Weight_Used": "30", "RIR": "2", "Reps_Done": "10"},
    # DEC-PROGRAMME-12: hinge-day accessories need a starting load in the fixture.
    {"Date": "2024-01-01", "Exercise": "Hip Thrust", "Weight_Used": "60", "RIR": "2", "Reps_Done": "8"},
    {"Date": "2024-01-01", "Exercise": "Single Leg DB RDL", "Weight_Used": "20", "RIR": "2", "Reps_Done": "8"},
    # Issue #72 accessory_optional default needs a starting load.
    {"Date": "2024-01-01", "Exercise": "Dumbell Curl (alternating)", "Weight_Used": "12", "RIR": "2", "Reps_Done": "10"},
]


# --- load arithmetic -------------------------------------------------------


def test_solve_load_inverts_the_e1rm_formula():
    e1rm = e1rm_mod.epley_rir_adjusted(150, 5, 2)
    solved = loads.solve_load(e1rm, reps=3, rir=2, increment_kg=0.5)
    # Forward check: the solved load must reproduce (at most) the target e1RM.
    assert solved <= e1rm_mod.load_for_reps(e1rm, 3, 2)
    assert e1rm_mod.epley_rir_adjusted(solved, 3, 2) <= e1rm + 1e-9


def test_rounding_never_goes_up():
    assert loads.round_down(158.57, 0.5) == 158.5
    assert loads.round_down(158.0, 0.5) == 158.0
    assert loads.round_down(0.3, 0.5) == 0.0


def test_multiple_check_survives_float_arithmetic():
    assert loads.is_multiple_of(158.5, 0.5)
    assert not loads.is_multiple_of(158.3, 0.5)
    assert loads.is_multiple_of(2.5, 0.5)


# --- config and templates --------------------------------------------------


def test_thresholds_come_from_config():
    thresholds = Thresholds.load()
    assert thresholds.increment_kg == 0.5      # the athlete's microplates
    assert thresholds.rounding == "down"
    assert thresholds.fatigue_load_multiplier == 0.95


def test_unsupported_rounding_mode_is_rejected(tmp_path):
    path = tmp_path / "thresholds.yaml"
    path.write_text(yaml.safe_dump({"load": {"rounding": "up"}}), encoding="utf-8")
    with pytest.raises(ValueError, match="unsupported rounding"):
        Thresholds.load(path)


def test_day_b_template_has_no_erector_work():
    template = SessionTemplate.load("hinge")
    defaults = {slot.default_exercise for slot in template.slots}
    assert "back_extension" not in defaults          # PRG-SCHED-001
    # No slot references the erector collection either.
    assert all(slot.collection != "erector" for slot in template.slots)
    assert defaults == {
        "broad_jump", "trap_bar_deadlift", "bench_press_narrow", "pull_up",
        "dumbbell_row", "single_leg_db_rdl", "hip_thrust", "split_squat",
        "seated_cable_leg_curl",
        # Issue #72 accessory_optional alternatives (hinge has no core group).
        "dumbell_curl_alternating", "lateral_raise", "barbell_calf_raises",
        "face_pull", "leg_extension", "pushups_chest_emphasis", "kettlebell_swing",
    }
    assert template.rep_ranges()["split_squat"] == (8, 10)


def test_template_without_prescription_block_is_rejected(tmp_path):
    path = tmp_path / "session-types.yaml"
    path.write_text(
        yaml.safe_dump({"schema_version": "2.2.0",
                        "session_types": {"hinge": {"required_lifts": []}}}),
        encoding="utf-8",
    )
    with pytest.raises(TemplateError, match="no prescription block"):
        SessionTemplate.load("hinge", path)


def test_template_with_a_typo_in_reps_is_rejected(tmp_path):
    path = tmp_path / "session-types.yaml"
    path.write_text(
        yaml.safe_dump({
            "schema_version": "2.2.0",
            "session_types": {"hinge": {"hinge_day": False, "prescription": {"slots": [
                {"id": "x", "collection": "hinge_main",
                 "default_exercise": "trap_bar_deadlift", "role": "primary",
                 "essential": True, "sets": 3,
                 "reps": {"low": 5, "high": 3}, "rir": {"low": 2, "high": 3}}
            ]}}},
        }),
        encoding="utf-8",
    )
    with pytest.raises(TemplateError, match="reps.low > reps.high"):
        SessionTemplate.load("hinge", path)


# --- the engine ------------------------------------------------------------



def _gathered_settings(conn, for_date):
    """The settings a build gathers once and shares, without building a prescription."""
    from strength_coach.prescribe import engine as engine_mod
    from strength_coach.prescribe.gather import load_config_bundle

    config = load_config_bundle()
    features = settings_profile.feature_settings(conn, for_date, config=config)
    return features, engine_mod._budget_config(conn, for_date, config)


def _view(conn, for_date):
    """The read seam a build hands to its stages."""
    from strength_coach.prescribe.store_view import StoreView

    return StoreView.from_connection(conn, for_date)


def test_the_drop_branch_is_decided_before_the_resolver(monkeypatch):
    from strength_coach.prescribe import engine as engine_mod
    from strength_coach.prescribe import volume_budget as volume_budget_mod

    calls: list[tuple] = []

    def applied(*args, **kwargs):
        calls.append((args, kwargs))
        return {"applied": True, "session_type": "volume_fill_hinge"}

    monkeypatch.setattr(volume_budget_mod, "plan_drop_from_store", applied)
    with store_with(BASE_HISTORY) as store:
        features, budget = _gathered_settings(store.connection, "2024-01-15")
        assert engine_mod._drop_branch_applies(
            _view(store.connection, "2024-01-15"),
            for_date="2024-01-15",
            session_type="hinge",
            drop_confirmed=False,
            projected_items=(),
            projected_sessions=0,
            features=features,
            budget=budget,
        )
        assert len(calls) == 1

    monkeypatch.setattr(
        volume_budget_mod, "plan_drop_from_store",
        lambda *args, **kwargs: {"applied": False},
    )
    with store_with(BASE_HISTORY) as store:
        features, budget = _gathered_settings(store.connection, "2024-01-15")
        assert not engine_mod._drop_branch_applies(
            _view(store.connection, "2024-01-15"),
            for_date="2024-01-15",
            session_type="hinge",
            drop_confirmed=False,
            projected_items=(),
            projected_sessions=0,
            features=features,
            budget=budget,
        )
        # Derived and synthetic session types are never probed: only the four catalogue
        # templates can be replaced, and plan_drop cannot load the others.
        for derived in ("accessory", "volume_fill_hinge", "technique"):
            assert not engine_mod._drop_branch_applies(
                _view(store.connection, "2024-01-15"),
                for_date="2024-01-15",
                session_type=derived,
                drop_confirmed=False,
                projected_items=(),
                projected_sessions=0,
                features=features,
                budget=budget,
            )


@pytest.mark.python_paths
def test_engine_builds_an_executable_prescription():
    with store_with(BASE_HISTORY) as store:
        prescription = build_prescription(store.connection, for_date="2024-01-08")

    assert prescription.executable, prescription.issues
    assert [item.exercise_id for item in prescription.items][0] == "broad_jump"
    assert all(item.load_kg is not None for item in prescription.items)
    for item in prescription.items:
        assert loads.is_multiple_of(item.load_kg, 0.5)
        if item.effort_model == "quality":
            assert item.rir_target is None
            assert item.quality_stop
            assert item.rationale_refs == ()
        else:
            assert item.rir_target == 2
            assert item.rationale_refs


def test_cli_prescription_header_shows_the_estimated_time(capsys):
    with store_with(BASE_HISTORY) as store:
        prescription = build_prescription(store.connection, for_date="2024-01-08")

    from strength_coach import cli

    cli._print_prescription(prescription)
    output = capsys.readouterr().out
    minutes = prescription.notes["session_time"]["estimated_minutes"]
    assert f"estimated time: ~{minutes:g} min" in output


@pytest.mark.python_paths
def test_stale_e1rm_falls_back_to_the_last_working_load():
    # History older than the 84-day window: no e1RM, but a real load was managed before.
    rows = [
        {"Date": "2023-01-01", "Exercise": "Safety Squat Bar", "Weight_Used": "100",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2023-01-01", "Exercise": "Competition Bench Press", "Weight_Used": "90",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2023-01-01", "Exercise": "Bench Press (narrow grip)", "Weight_Used": "90",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2023-01-01", "Exercise": "Lateral Raise", "Weight_Used": "12.5",
         "RIR": "2", "Reps_Done": "10"},
        {"Date": "2024-01-07", "Exercise": "Dumbbell Row", "Weight_Used": "30",
         "RIR": "2", "Reps_Done": "10"},
        {"Date": "2024-01-07", "Exercise": "Seated Cable Leg Curl", "Weight_Used": "30",
         "RIR": "2", "Reps_Done": "10"},
        # A recent session for a lift the test does not inspect, so the gap is not the variable
        # under test (continuity is covered in test_continuity.py).
        {"Date": "2024-01-07", "Exercise": "Competition Bench Press", "Weight_Used": "90",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-07", "Exercise": "Dumbell Curl (alternating)", "Weight_Used": "12",
         "RIR": "2", "Reps_Done": "10"},
    ]
    with store_with(rows) as store:
        prescription = build_prescription(store.connection, for_date="2024-01-08",
                                          session_type="squat")

    assert prescription.executable, prescription.issues
    squat = next(i for i in prescription.items if i.exercise_id == "ssb_squat")
    assert squat.load_kg == 100.0
    assert any("no e1RM" in warning for warning in prescription.warnings)


@pytest.mark.python_paths
def test_profile_e1rm_rep_caps_reach_flag_off_build():
    """The profile caps judge the flag-off basis frame, not only the Rust document."""
    rows = [
        {"Date": "2024-01-01", "Exercise": "Safety Squat Bar", "Weight_Used": "100",
         "RIR": "2", "Reps_Done": "8"},
        {"Date": "2024-01-01", "Exercise": "Competition Bench Press", "Weight_Used": "90",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-01", "Exercise": "Bench Press (narrow grip)", "Weight_Used": "90",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-01", "Exercise": "Lateral Raise", "Weight_Used": "12.5",
         "RIR": "2", "Reps_Done": "10"},
        {"Date": "2024-01-07", "Exercise": "Dumbbell Row", "Weight_Used": "30",
         "RIR": "2", "Reps_Done": "10"},
        {"Date": "2024-01-07", "Exercise": "Seated Cable Leg Curl", "Weight_Used": "30",
         "RIR": "2", "Reps_Done": "10"},
        {"Date": "2024-01-07", "Exercise": "Competition Bench Press", "Weight_Used": "90",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-07", "Exercise": "Dumbell Curl (alternating)", "Weight_Used": "12",
         "RIR": "2", "Reps_Done": "10"},
    ]
    with store_with(rows) as store:
        before = build_prescription(
            store.connection, for_date="2024-01-08", session_type="squat"
        )
        settings_profile.save(
            store.connection,
            set_values={"e1rm.max_reliable_reps": 5, "e1rm.max_usable_reps": 5},
            effective_from="2024-01-02",
        )
        after = build_prescription(
            store.connection, for_date="2024-01-08", session_type="squat"
        )

    before_squat = next(item for item in before.items if item.exercise_id == "ssb_squat")
    after_squat = next(item for item in after.items if item.exercise_id == "ssb_squat")
    assert before_squat.e1rm_quality == "ok"
    assert before_squat.load_kg is not None and before_squat.load_kg > 100.0
    assert after_squat.e1rm_quality is None
    assert after_squat.load_kg == 100.0
    assert any("no e1RM" in warning for warning in after.warnings)


@pytest.mark.python_paths
def test_bodyweight_work_without_history_starts_at_bodyweight():
    rows = [
        {"Date": "2024-01-01", "Exercise": "Safety Squat Bar", "Weight_Used": "100",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-01", "Exercise": "Bench Press (narrow grip)", "Weight_Used": "90",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-01", "Exercise": "Lateral Raise", "Weight_Used": "12.5",
         "RIR": "2", "Reps_Done": "10"},
    ]
    with store_with(rows) as store:
        prescription = build_prescription(store.connection, for_date="2024-01-08",
                                          session_type="squat")

    erector = next(i for i in prescription.items if i.exercise_id == "back_extension")
    assert erector.load_kg == 0.0
    assert erector.load_basis == "bodyweight_total"
    assert any("starting at bodyweight" in warning for warning in prescription.warnings)


def test_engine_does_not_look_ahead():
    with store_with(BASE_HISTORY) as store:
        before = build_prescription(store.connection, for_date="2024-01-08")

    future = BASE_HISTORY + [
        {"Date": "2024-03-01", "Exercise": "Trap Bar Deadlift",
         "Weight_Used": "300", "RIR": "2", "Reps_Done": "1"},
    ]
    with store_with(future) as store:
        after = build_prescription(store.connection, for_date="2024-01-08")

    # A monster single in the future must not change today's load.
    assert [i.load_kg for i in before.items] == [i.load_kg for i in after.items]


def test_readiness_no_longer_changes_a_prescription():
    with store_with(BASE_HISTORY) as store:
        poor = build_prescription(store.connection, for_date="2024-01-08")
        context = RuleContext.from_store(store.connection, end="2024-01-08")
        assert not validate_references(poor, context, store.connection)
    with store_with(
        BASE_HISTORY
    ) as store:
        good = build_prescription(store.connection, for_date="2024-01-08")

    assert [(i.sets, i.load_kg, i.rir_target) for i in poor.items] == [
        (i.sets, i.load_kg, i.rir_target) for i in good.items
    ]
    assert not any("MOD-FAT-001" in warning for warning in poor.warnings)
    assert not any(
        "MOD-FAT-001" in ref for item in poor.items for ref in item.rationale_refs
    )


@pytest.mark.python_paths
def test_a_missing_e1rm_is_reported_not_invented():
    rows = [
        {"Date": "2024-01-01", "Exercise": "Competition Bench Press",
         "Weight_Used": "90", "RIR": "2", "Reps_Done": "5"},
    ]
    with store_with(rows) as store:
        prescription = build_prescription(store.connection, for_date="2024-01-08")

    bench = next(i for i in prescription.items if i.exercise_id.startswith("bench_press"))
    assert bench.load_kg is None
    assert "no usable e1RM" in bench.unknown_load_reason
    assert not prescription.executable
    assert any(issue.startswith("NO_LOAD:") for issue in prescription.issues)


@pytest.mark.python_paths
def test_four_hinge_exposures_in_one_week_break_the_spinal_cap():
    # One exposure = exercise x session, weighted 2 per hinge session. Three performed
    # sessions (6) plus the proposed Friday session (2) exceed the raised cap of 6.
    history = week_sessions("2024-01-29", "2024-01-30", "2024-01-31")
    with store_with(history) as store:
        prescription = build_prescription(store.connection, for_date="2024-02-02")
        assert not prescription.executable
        assert any(issue.startswith("SPINAL_CAP:") for issue in prescription.issues)


def test_a_hinge_in_a_previous_week_does_not_consume_this_weeks_cap():
    history = week_sessions("2024-01-22")   # previous ISO week
    with store_with(history) as store:
        prescription = build_prescription(store.connection, for_date="2024-01-29")
    assert not any(issue.startswith("SPINAL_CAP:") for issue in prescription.issues)


@pytest.mark.python_paths
def test_fixed_path_prescribes_the_slot_default_not_the_most_recent_member():
    """Issue #113: the default is the fixed-template choice; recent history
    for another collection member does not rotate the fixed path (the
    resolver owns rotation when enabled)."""
    rows = BASE_HISTORY + [
        {"Date": "2024-01-05", "Exercise": "Bench Press (2s pause)",
         "Weight_Used": "80", "RIR": "2", "Reps_Done": "5"},
    ]
    with store_with(rows) as store:
        prescription = build_prescription(store.connection, for_date="2024-01-08")
    bench = next(i for i in prescription.items if i.exercise_id.startswith("bench_press"))
    assert bench.exercise_id == "bench_press_narrow"


@pytest.mark.python_paths
def test_accessories_progress_by_double_progression():
    rows = [
        {"Date": "2024-01-01", "Exercise": "Dumbbell Row",
         "Weight_Used": "12.5", "RIR": "2", "Reps_Done": "12"},   # top of 8-12 at RIR 2
    ]
    with store_with(rows) as store:
        prescription = build_prescription(
            store.connection, for_date="2024-01-08", session_type="bench_squat"
        )
    row = next(i for i in prescription.items if i.exercise_id == "dumbbell_row")
    assert row.load_kg == 13.0
    assert "PRG-DP-001" in row.rationale_refs


def test_core_work_is_prescribed_on_the_strength_days_only():
    # Issue #72: core is a choose_one group on squat/bench days, never hinge.
    for session in ("squat", "bench_squat", "bench_hinge"):
        template = SessionTemplate.load(session)
        groups = dict(template.choose_one)
        assert groups["core"][0] == "core_anti_extension"
        assert "core_flexion" in groups["core"]
    hinge = SessionTemplate.load("hinge")
    assert "core" not in dict(hinge.choose_one)


def test_rep_ranges_are_pooled_across_every_day():
    # PRG-DP-001 scopes the whole accessory collection; a per-day map left it unassessable
    # (OPEN-QUESTIONS Q16, now answered).
    from strength_coach.prescribe import templates

    ranges = templates.all_rep_ranges()
    assert {"back_extension", "split_squat", "ab_wheel", "hanging_leg_raise"} <= set(ranges)


@pytest.mark.slow
def test_double_progression_is_assessable_on_every_day():
    rows = BASE_HISTORY + [
        {"Date": "2024-01-01", "Exercise": "Back Extension", "Weight_Used": "10",
         "RIR": "2", "Reps_Done": "12"},
        {"Date": "2024-01-01", "Exercise": "Ab Wheel", "Weight_Used": "0",
         "RIR": "2", "Reps_Done": "8"},
        {"Date": "2024-01-01", "Exercise": "Hanging Leg Raise", "Weight_Used": "0",
         "RIR": "2", "Reps_Done": "10"},
        {"Date": "2024-01-01", "Exercise": "Pull-ups (wide grip)", "Weight_Used": "0",
         "RIR": "2", "Reps_Done": "8"},
    ]
    with store_with(rows) as store:
        for session_type in ("squat", "hinge", "bench_squat", "bench_hinge"):
            prescription = build_prescription(
                store.connection, for_date="2024-01-08", session_type=session_type
            )
            assert not any(
                "PRG-DP-001 not assessable" in warning for warning in prescription.warnings
            ), session_type


def test_every_rationale_reference_resolves():
    with store_with(BASE_HISTORY) as store:
        prescription = build_prescription(store.connection, for_date="2024-01-08")
        context = RuleContext.from_store(store.connection, end="2024-02-01")
        assert validate_references(prescription, context, store.connection) == []


@pytest.mark.python_paths
def test_vertical_pull_slot_default_is_pull_up_on_the_fixed_path():
    # DEC-PULL-02 loads are never compared between pull-up and lat pulldown;
    # issue #113 makes the slot default (pull_up) the fixed-path choice even
    # when lat pulldown was trained more recently.
    rows = BASE_HISTORY + [
        {"Date": "2024-01-03", "Exercise": "Lat Pulldown", "Weight_Used": "60",
         "RIR": "2", "Reps_Done": "10"},
    ]
    with store_with(rows) as store:
        prescription = build_prescription(store.connection, for_date="2024-01-08")
    pull = next(
        item for item in prescription.items
        if item.exercise_id in {"pull_up", "lat_pulldown"}
    )
    assert pull.exercise_id == "pull_up"


def test_day_a_opens_with_power_work_and_no_load_progression_citation():
    rows = BASE_HISTORY + [
        {"Date": "2024-01-01", "Exercise": "Box Jumps", "Weight_Used": "0",
         "RIR": "4", "Reps_Done": "4"},
    ]
    with store_with(rows) as store:
        prescription = build_prescription(
            store.connection, for_date="2024-01-08", session_type="squat"
        )

    first = prescription.items[0]
    assert first.exercise_id == "box_jump"
    assert first.load_basis == "bodyweight_total"
    assert first.rationale_refs == ()          # power is intent, not a rule
    assert any("power work" in warning for warning in prescription.warnings)


def test_power_slot_ignores_external_load_history():
    rows = BASE_HISTORY + [
        {"Date": "2024-01-01", "Exercise": "Box Jumps", "Weight_Used": "20",
         "RIR": "4", "Reps_Done": "4"},
    ]
    with store_with(rows) as store:
        prescription = build_prescription(
            store.connection, for_date="2024-01-08", session_type="squat"
        )

    first = prescription.items[0]
    assert first.exercise_id == "box_jump"
    assert first.load_kg == 0.0
    assert first.load_basis == "bodyweight_total"
    assert "PRG-DP-001" not in first.rationale_refs
    assert "MOD-E1RM-001" not in first.rationale_refs


def test_recent_stress_is_attached_as_an_advisory_only():
    rows = BASE_HISTORY + [
        {"Date": "2024-01-01", "Exercise": "Safety Squat Bar", "Weight_Used": "100",
         "RIR": "2", "Reps_Done": "5"}
        for _ in range(10)
    ]
    with store_with(rows) as store:
        prescription = build_prescription(
            store.connection, for_date="2024-01-02", session_type="squat"
        )

    stress = prescription.notes["recent_stress"]["ssb_squat"]
    assert stress["status"] == "high"
    assert any("recent stress: ssb_squat high" in w for w in prescription.warnings)
    # The advisory did not add a load modifier or a rule citation.
    assert not any("MOD-FAT" in ref for item in prescription.items for ref in item.rationale_refs)


@pytest.mark.python_paths
def test_selection_b_requires_confirmation():
    from unittest.mock import patch

    from strength_coach.prescribe import selection as selection_mod

    def fake_select(store, context, day, **kwargs):
        return [selection_mod.SlotSelection(
            slot_id="bench_support",
            current="bench_press_narrow",
            suggested="bench_press_pause",
            changed=True,
            source="python",
            reason="test substitution",
            candidates=(),
            comparison_class="B",
            requires_confirmation=True,
        )]

    rows = BASE_HISTORY + [
        {"Date": "2024-01-08", "Exercise": "Bench Press (narrow grip)", "Weight_Used": "90",
         "RIR": "2", "Reps_Done": "5"},
    ]
    with (
        store_with(rows) as store,
        patch("strength_coach.prescribe.selection.select_from_store", fake_select),
    ):
        prescription = build_prescription(
            store.connection, for_date="2024-01-15", session_type="hinge",
            apply_selection=True,
        )
    ids = {item.exercise_id for item in prescription.items}
    assert "bench_press_pause" not in ids
    assert "bench_press_narrow" in ids
    assert any("requires confirmation" in warning for warning in prescription.warnings)
    assert prescription.notes["selection"]["applied"] is False
    assert prescription.notes["selection"]["requested"] is True


@pytest.mark.python_paths
def test_selection_c_is_never_automatic():
    from strength_coach.prescribe import selection as selection_mod

    def fake_select(store, context, day, **kwargs):
        return [selection_mod.SlotSelection(
            slot_id="accessory_pull_up",
            current="pull_up",
            suggested="lat_pulldown",
            changed=True,
            source="python",
            reason="test substitution",
            candidates=(),
            comparison_class="C",
            requires_confirmation=True,
        )]

    rows = BASE_HISTORY + [
        {"Date": "2024-01-08", "Exercise": "Lat Pulldown", "Weight_Used": "60",
         "RIR": "2", "Reps_Done": "10"},
    ]
    with store_with(rows) as store:
        from unittest.mock import patch
        with patch("strength_coach.prescribe.selection.select_from_store", fake_select):
            prescription = build_prescription(
                store.connection, for_date="2024-01-15", session_type="hinge",
                apply_selection=True, selection_confirmed=True,
            )
        assert "lat_pulldown" not in {item.exercise_id for item in prescription.items}
        assert "pull_up" in {item.exercise_id for item in prescription.items}
        assert any("different lift/load basis" in warning for warning in prescription.warnings)
        assert prescription.notes["selection"]["slots"][0]["blocked_reason"]
        assert prescription.notes["selection"]["applied"] is False


def test_per_lift_adjustment_can_only_lower_a_load():
    rows = BASE_HISTORY + [
        {"Date": "2024-01-06", "Exercise": "Trap Bar Deadlift", "Weight_Used": "100",
         "RIR": "0", "Reps_Done": "5"},
    ]
    with store_with(rows) as store:
        prescription = build_prescription(
            store.connection, for_date="2024-01-08", session_type="hinge"
        )

    entry = prescription.notes["per_lift_adjustment"]["trap_bar_deadlift"]
    assert entry["triggered"] is True
    assert entry["adjustment"] <= -0.15
    assert any("per-lift adjustment applied" in warning for warning in prescription.warnings)
    affected = next(
        item for item in prescription.items if item.exercise_id == "trap_bar_deadlift"
    )
    assert any(
        ref.startswith("per_lift_adjustment:") for ref in affected.rationale_refs
    )


@pytest.mark.python_paths
def test_apply_selection_rebuilds_the_item_and_cites_mod_select(monkeypatch):
    from strength_coach.prescribe import selection as selection_mod
    from strength_coach.prescribe.engine import validate_references

    def fake_select(store, context, day, **kwargs):
        return [selection_mod.SlotSelection(
            slot_id="bench_support",
            current="bench_press_narrow",
            suggested="bench_press_pause",
            changed=True,
            source="python",
            reason="test substitution",
            candidates=(),
            comparison_class="B",
            requires_confirmation=True,
        )]

    monkeypatch.setattr("strength_coach.prescribe.selection.select_from_store", fake_select)
    rows = BASE_HISTORY + [
        {"Date": "2024-01-08", "Exercise": "Lat Pulldown", "Weight_Used": "60",
         "RIR": "2", "Reps_Done": "10"},
    ]
    with store_with(rows) as store:
        prescription = build_prescription(
            store.connection, for_date="2024-01-15", session_type="hinge",
            apply_selection=True, selection_confirmed=True,
        )
        item = next(i for i in prescription.items if i.exercise_id == "bench_press_pause")
        assert "MOD-SELECT-001" in item.rationale_refs
        assert prescription.notes["selection"]["applied"] is True
        assert prescription.notes["selection"]["slots"][0]["applied"] is True
        context = RuleContext.from_store(store.connection, end="2024-01-15")
        assert validate_references(prescription, context, store.connection) == []


@pytest.mark.python_paths
def test_main_lifts_carry_a_standardised_warmup_ramp():
    with store_with(BASE_HISTORY) as store:
        prescription = build_prescription(
            store.connection, for_date="2024-01-15", session_type="hinge",
        )
    main = next(item for item in prescription.items if item.essential and item.load_kg)
    assert main.warmup[0].load_kg == 20.0
    assert [w.percent for w in main.warmup[1:]] == [0.50, 0.70, 0.85]
    assert [w.reps for w in main.warmup] == [10, 5, 3, 2]
    assert all(0 < w.load_kg <= main.load_kg for w in main.warmup)
    accessory = next(item for item in prescription.items if not item.essential)
    assert accessory.warmup == ()


def test_empty_bar_rung_is_capped_deduplicated_and_disableable():
    with store_with(BASE_HISTORY) as store:
        prescription = build_prescription(
            store.connection, for_date="2024-01-15", session_type="hinge",
        )
    main = next(item for item in prescription.items if item.essential and item.load_kg)
    config = warmup_mod.WarmupConfig(
        percents=(0.50, 0.70, 0.85), reps=(5, 3, 2), bar_kg=20.0, bar_reps=10,
    )
    heavy = replace(main, load_kg=100.0, rounding_increment_kg=2.5, warmup=())
    heavy_ramps = warmup_mod.for_item(heavy, config)
    assert [w.load_kg for w in heavy_ramps] == [20.0, 50.0, 70.0, 85.0]
    assert [w.reps for w in heavy_ramps] == [10, 5, 3, 2]

    light = replace(heavy, load_kg=30.0)
    light_ramps = warmup_mod.for_item(light, config)
    assert light_ramps[0].load_kg == 15.0
    assert len(light_ramps) == 3

    assert len(warmup_mod.for_item(heavy, replace(config, bar_kg=0.0))) == 3


def test_minimum_session_is_optional_volume_only_and_keeps_main_lifts_by_default():
    with store_with(BASE_HISTORY) as store:
        normal = build_prescription(
            store.connection, for_date="2024-01-15", session_type="hinge",
        )
    with store_with(BASE_HISTORY) as store:
        minimum = build_prescription(
            store.connection, for_date="2024-01-15", session_type="hinge",
            minimum_session=True, minimum_target_minutes=30,
        )
    note = minimum.notes.get("minimum_session")
    assert note is not None
    assert note["requested"] is True
    by_normal = {item.exercise_id: item for item in normal.items}
    for item in minimum.items:
        original = by_normal[item.exercise_id]
        assert item.load_kg == original.load_kg
        assert item.rir_target == original.rir_target
        if item.essential:
            assert item.sets == original.sets
    assert "MOD-MIN-001" in " ".join(minimum.warnings)


@pytest.mark.python_paths
def test_minimum_session_refuses_a_hard_constraint_veto():
    from strength_coach.store import repositories

    with store_with(BASE_HISTORY) as store:
        repositories.append_athlete_constraint(
            store.connection, kind="injury", region="low_back", severity="hard_exclude",
            forbidden_exercises=["trap_bar_deadlift"],
        )
        minimum = build_prescription(
            store.connection, for_date="2024-01-15", session_type="hinge",
            minimum_session=True, minimum_target_minutes=30,
        )
    note = minimum.notes["minimum_session"]
    assert note["status"] == "unavailable"
    assert note["applied"] is False
    assert "CONSTRAINT_VETO" in note["reason"]


def test_profile_session_minutes_is_required_and_fits_the_session():
    from strength_coach.store import repositories

    with store_with(BASE_HISTORY) as store:
        repositories.append_athlete_profile(
            store.connection, effective_from="2024-01-01",
            sessions_per_week_target=3, max_session_minutes=45,
        )
        lowered = build_prescription(
            store.connection, for_date="2024-01-15", session_type="hinge",
        )
        repositories.append_athlete_profile(
            store.connection, effective_from="2024-01-15",
            sessions_per_week_target=3, max_session_minutes=120,
        )
        raised = build_prescription(
            store.connection, for_date="2024-01-16", session_type="hinge",
        )
    assert lowered.notes["time_fit"]["target_minutes"] == 45
    assert lowered.notes["session_time"]["planned_minutes"] == 45
    assert "default_minutes" not in lowered.notes["session_time"]
    assert lowered.notes["time_fit"]["status"] in {"applied", "partial"}
    assert any("MOD-TIME-001" in warning for warning in lowered.warnings)
    if lowered.notes["time_fit"]["status"] == "applied":
        assert lowered.notes["session_time"]["estimated_minutes"] <= 45
    else:
        assert lowered.notes["session_time"]["estimated_minutes"] > 45

    assert raised.notes["time_fit"]["target_minutes"] == 120
    assert raised.notes["session_time"]["planned_minutes"] == 120
    assert raised.notes["time_fit"]["status"] == "already_within"
    assert not any("MOD-TIME-001" in warning for warning in raised.warnings)


def test_time_fit_can_reduce_main_sets_after_accessories():
    from strength_coach.store import repositories

    with store_with(BASE_HISTORY) as store:
        repositories.append_athlete_profile(
            store.connection, effective_from="2024-01-01",
            sessions_per_week_target=3, max_session_minutes=10,
        )
        prescription = build_prescription(
            store.connection, for_date="2024-01-15", session_type="hinge",
        )
    note = prescription.notes["time_fit"]
    assert note["trimmed_accessory_sets"] > 0
    assert note["trimmed_essential_sets"] > 0
    assert note["main_lifts_preserved"] is True
    assert any(item.essential for item in prescription.items)
    assert note["status"] in {"applied", "partial"}


def test_e1rm_source_width_is_exposed_on_the_item():
    rows = week_sessions("2024-01-01", "2024-01-03")
    with store_with(rows) as store:
        prescription = build_prescription(
            store.connection, for_date="2024-01-08", session_type="hinge"
        )
    item = next(i for i in prescription.items if i.exercise_id == "trap_bar_deadlift")
    assert item.e1rm_source_sets == 2
    assert not any("one eligible set" in warning for warning in prescription.warnings)


# --- MOD-SPINE-001: trim non-essential spinal work -------------------------


@pytest.mark.python_paths
def test_weighted_spinal_cost_keeps_a_fitting_nonessential_exposure():
    # The weighted policy lowers the same exposures enough that the squat session fits; the
    # erector slot stays because the effective weekly cost no longer exceeds the cap.
    history = [
        {"Date": "2024-01-01", "Exercise": "Trap Bar Deadlift", "Weight_Used": "150",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-01", "Exercise": "Back Extension", "Weight_Used": "0",
         "RIR": "2", "Reps_Done": "12"},
        {"Date": "2024-01-02", "Exercise": "Trap Bar Deadlift", "Weight_Used": "150",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-02", "Exercise": "Back Extension", "Weight_Used": "0",
         "RIR": "2", "Reps_Done": "12"},
        # The squat session needs its own e1RM and its accessories need history, or it would
        # be rejected for NO_LOAD before the spinal question is reached.
        {"Date": "2024-01-01", "Exercise": "Safety Squat Bar", "Weight_Used": "120",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-01", "Exercise": "Competition Bench Press", "Weight_Used": "90",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-01", "Exercise": "Bench Press (narrow grip)", "Weight_Used": "90",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-01", "Exercise": "Dumbbell Row", "Weight_Used": "30",
         "RIR": "2", "Reps_Done": "10"},
        {"Date": "2024-01-01", "Exercise": "Seated Cable Leg Curl", "Weight_Used": "30",
         "RIR": "2", "Reps_Done": "10"},
        {"Date": "2024-01-01", "Exercise": "Dumbell Curl (alternating)", "Weight_Used": "12",
         "RIR": "2", "Reps_Done": "10"},
    ]
    with store_with(history) as store:
        prescription = build_prescription(
            store.connection, for_date="2024-01-03", session_type="squat"
        )

    assert prescription.executable
    assert any(item.exercise_id == "back_extension" for item in prescription.items)
    assert prescription.notes["spinal_trim"]["applied"] is False
    assert prescription.notes["spinal_cap"]["cost"] <= prescription.notes["spinal_cap"]["cap"]


@pytest.mark.python_paths
def test_the_spinal_veto_survives_when_essential_work_causes_the_overage():
    # Three performed hinge sessions already cost 6. A fourth in the same week cannot be
    # fixed by dropping an accessory: the trap bar is essential, so the veto must stand and
    # the issue must name the exposures.
    history = [
        {"Date": "2024-01-01", "Exercise": "Trap Bar Deadlift", "Weight_Used": "150",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-02", "Exercise": "Trap Bar Deadlift", "Weight_Used": "150",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-03", "Exercise": "Back Extension", "Weight_Used": "0",
         "RIR": "2", "Reps_Done": "12"},
        {"Date": "2024-01-03", "Exercise": "Trap Bar Deadlift", "Weight_Used": "150",
         "RIR": "2", "Reps_Done": "5"},
    ]
    with store_with(history) as store:
        prescription = build_prescription(
            store.connection, for_date="2024-01-04", session_type="hinge"
        )

    assert not prescription.executable
    assert prescription.notes["spinal_trim"]["applied"] is False
    cap_issues = [issue for issue in prescription.issues if issue.startswith("SPINAL_CAP:")]
    assert cap_issues
    assert "trap_bar_deadlift" in cap_issues[0]
    assert "back_extension" in cap_issues[0]


# --- the input document ----------------------------------------------------


@pytest.mark.python_paths
def test_a_document_build_needs_no_connection(monkeypatch):
    """`build_from_inputs` runs after the store is closed and matches the adapter.

    This is the boundary's whole claim: the document plus the derived block are enough, so a
    build cannot depend on the database still being open. Closing the store first means any
    remaining read would fail loudly rather than quietly succeed.
    """
    from strength_coach.prescribe import engine as engine_mod
    from strength_coach.prescribe import gather
    from strength_coach.prescribe.inputs import (
        SCHEMA_VERSION,
        HistoryInputs,
        PrescriptionInputs,
    )
    from strength_coach.prescribe.store_view import StoreView

    rows = week_sessions("2024-01-02", "2024-01-04", "2024-01-09", "2024-01-11")
    with store_with(rows) as store:
        direct = build_prescription(store.connection, for_date="2024-01-15", session_type="squat")
        view = StoreView.from_connection(store.connection, "2024-01-15")
        history = gather.history_inputs(store.connection)
        document = PrescriptionInputs(
            schema_version=SCHEMA_VERSION,
            for_date="2024-01-15",
            session_type="squat",
            history=HistoryInputs(sets=history.sets, sessions=history.sessions),
            profile=gather.profile_inputs(store.connection, "2024-01-15"),
            dated=gather.dated_state_inputs(store.connection, "2024-01-15"),
            config=view.config,
            catalogue=gather.catalogue_inputs(),
            derived=gather.derived_inputs(
                view, window_days=view.features.thresholds.e1rm_window_days,
            ),
            document=None,
        )
        # Poison the connection rather than closing it: sqlite3 keeps answering after
        # `close()` on a pooled handle, so a read would silently succeed. A view that has no
        # connection at all is the real claim under test.
        store.close()
        # WP2 ratchet: the converted sites must read their document, not the config files.
        # A fall-through to `load()` fails here instead of quietly reading disk.
        from strength_coach.features import recent_stress
        from strength_coach.prescribe import minimum_session as minimum_session_mod
        from strength_coach.prescribe import schemes as schemes_mod

        def _must_not_load(*_args, **_kwargs):
            raise AssertionError("a document build called a config file loader")

        for config_type in (
            minimum_session_mod.MinimumSessionConfig,
            schemes_mod.Schemes,
            recent_stress.StressConfig,
        ):
            monkeypatch.setattr(config_type, "load", staticmethod(_must_not_load))

        # WP5 ratchet: a document build rebuilds the taxonomy from its catalogue and never
        # falls back to the process singleton.
        from strength_coach.utils import exercises as exercises_mod

        def _must_not_read_taxonomy(*_args, **_kwargs):
            raise AssertionError("a document build read the taxonomy singleton")

        monkeypatch.setattr(exercises_mod, "taxonomy", _must_not_read_taxonomy)

        from_document = engine_mod.build_from_inputs(document)

    assert from_document.items == direct.items
    assert from_document.notes == direct.notes
    assert from_document.warnings == direct.warnings
    assert from_document.issues == direct.issues


def test_build_from_inputs_matches_the_conn_adapter():
    """The document path and the connection path produce the same prescription.

    `build_prescription` gathers the document and then calls `build_from_inputs`, so the two
    must agree on every field. This is the parity check that keeps the seam honest: a document
    that lost a dated fact would change the plan here, not silently in production.
    """
    from strength_coach.prescribe import engine as engine_mod
    from strength_coach.prescribe import gather
    from strength_coach.prescribe.inputs import (
        SCHEMA_VERSION,
        HistoryInputs,
        PrescriptionInputs,
    )
    from strength_coach.prescribe.store_view import StoreView

    rows = week_sessions("2024-01-02", "2024-01-04", "2024-01-09", "2024-01-11")
    with store_with(rows) as store:
        direct = build_prescription(store.connection, for_date="2024-01-15", session_type="squat")
        view = StoreView.from_connection(store.connection, "2024-01-15")
        history = gather.history_inputs(store.connection)
        document = PrescriptionInputs(
            schema_version=SCHEMA_VERSION,
            for_date="2024-01-15",
            session_type="squat",
            history=HistoryInputs(sets=history.sets, sessions=history.sessions),
            profile=gather.profile_inputs(store.connection, "2024-01-15"),
            dated=gather.dated_state_inputs(store.connection, "2024-01-15"),
            config=view.config,
            catalogue=gather.catalogue_inputs(),
            derived=gather.derived_inputs(
                view, window_days=view.features.thresholds.e1rm_window_days,
            ),
            document=None,
        )
        from_document = engine_mod.build_from_inputs(document, store=view)

    assert from_document.for_date == direct.for_date
    assert from_document.session_type == direct.session_type
    assert from_document.items == direct.items
    assert from_document.warnings == direct.warnings
    assert from_document.issues == direct.issues
    assert from_document.notes == direct.notes

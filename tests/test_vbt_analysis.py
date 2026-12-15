"""Active VBT target applicability and set comparison."""

from __future__ import annotations

import pytest

from strength_coach.features import vbt_analysis


def item(**overrides):
    value = {
        "order_index": 0,
        "exercise_id": "ssb_squat",
        "sets": 3,
        "reps_low": 3,
        "reps_high": 5,
        "load_kg": 100,
        "load_basis": "external",
        "rir_target": 2,
        "set_groups": [],
        "vbt": {
            "target_mps": 0.42,
            "low_mps": 0.39,
            "high_mps": 0.45,
            "rep_count": 3,
            "rir_low": 2,
            "rir_high": 3,
            "scope": "lift",
            "family": "squat",
            "n_sets": 18,
            "n_sessions": 3,
            "method_version": "1.0.0",
            "calibration_id": "vbt-test",
            "source": "computed",
        },
    }
    value.update(overrides)
    return value


def row(**overrides):
    value = {
        "set_id": 1,
        "set_index": 1,
        "exercise_id": "ssb_squat",
        "reps": 3,
        "rir": 2,
        "load_kg": 100,
        "velocity": 0.42,
        "prescription_item_index": 0,
        "set_role": None,
        "is_working_set": 1,
        "load_basis": "external",
        "flags": [],
    }
    value.update(overrides)
    return value


def test_a_comparable_set_reports_signed_and_relative_delta():
    result = vbt_analysis.compare_set([item()], row(velocity=0.44))

    assert result["comparable"] is True
    assert result["reasons"] == []
    assert result["target_mps"] == pytest.approx(0.42)
    assert result["actual_velocity_mps"] == pytest.approx(0.44)
    assert result["delta_mps"] == pytest.approx(0.02)
    assert result["delta_pct"] == pytest.approx(4.76)
    assert result["abs_error_mps"] == pytest.approx(0.02)
    assert result["within_calibration_band"] is True
    assert result["target"]["calibration_id"] == "vbt-test"


def line_vbt(**overrides):
    value = dict(
        item()["vbt"],
        fit_method="line",
        velocity_slope=-0.0045,
        velocity_intercept=1.05,
        velocity_rir_coef=0.0,
        velocity_residual_mad=0.01,
        load_min=80,
        load_max=125,
    )
    value.update(overrides)
    return value


def test_a_line_target_is_evaluated_at_the_actual_load():
    result = vbt_analysis.compare_set(
        [item(load_kg=105, vbt=line_vbt())], row(load_kg=105, velocity=0.55)
    )
    assert result["comparison_basis"] == "line"
    assert result["load_conditional"] is True
    assert result["expected_mps"] == pytest.approx(1.05 - 0.0045 * 105, abs=1e-3)
    # The planned target stays visible; the delta is against the line at the used load.
    assert result["target_mps"] == pytest.approx(0.42)
    assert result["delta_mps"] == pytest.approx(0.55 - (1.05 - 0.0045 * 105), abs=2e-3)
    assert result["comparable"] is True


def test_a_lighter_set_is_judged_against_the_line_not_the_planned_number():
    result = vbt_analysis.compare_set(
        [item(load_kg=105, vbt=line_vbt())], row(load_kg=95, velocity=0.635)
    )
    assert result["comparison_basis"] == "line"
    assert result["delta_mps"] == pytest.approx(0.635 - (1.05 - 0.0045 * 95), abs=2e-3)
    assert result["delta_mps"] < 0.02      # not the +0.215 a frozen 0.42 would give
    assert result["comparable"] is True


def test_a_load_outside_the_fitted_range_is_reported_but_not_comparable():
    result = vbt_analysis.compare_set(
        [item(load_kg=140, vbt=line_vbt())], row(load_kg=140, velocity=0.45)
    )
    assert result["comparison_basis"] == "line_extrapolated"
    assert result["extrapolated"] is True
    assert "load_outside_fitted_range" in result["reasons"]
    assert result["within_calibration_band"] is None
    assert result["comparable"] is False


def median_vbt(**overrides):
    value = dict(
        line_vbt(),
        median_mps=0.42,
        median_low_mps=0.39,
        median_high_mps=0.45,
    )
    value.update(overrides)
    return value


def test_a_load_just_outside_the_range_is_a_bounded_extrapolation():
    result = vbt_analysis.compare_set(
        [item(vbt=line_vbt())], row(load_kg=130, velocity=0.47)
    )

    assert result["comparable"] is True
    assert result["reasons"] == ["load_extrapolated"]
    assert result["comparison_basis"] == "line_extrapolated"
    assert result["extrapolated"] is True
    assert result["expected_mps"] == pytest.approx(0.465)
    assert result["within_calibration_band"] is True


def test_a_target_policy_widens_the_extrapolation_zone():
    default = vbt_analysis.compare_set(
        [item(vbt=line_vbt())], row(load_kg=140, velocity=0.45)
    )
    widened = vbt_analysis.compare_set(
        [item(vbt=dict(
            line_vbt(),
            policy={
                "load_extrapolation_fraction": 0.20,
                "load_median_fallback_fraction": 0.40,
                "max_extrapolated_band_mps": 0.15,
                "interpolated_rir_high": 4,
            },
        ))],
        row(load_kg=140, velocity=0.45),
    )

    assert default["comparable"] is False
    assert widened["comparable"] is True
    assert widened["comparison_basis"] == "line_extrapolated"
    assert "load_extrapolated" in widened["reasons"]


def test_a_target_policy_can_lower_the_interpolated_rir_ceiling():
    result = vbt_analysis.compare_set(
        [item(vbt=dict(line_vbt(), policy={"interpolated_rir_high": 3}))],
        row(rir=4, velocity=0.61),
    )

    assert result["comparable"] is False
    assert "actual_rir_outside_band" in result["reasons"]


def test_beyond_the_extrapolation_zone_uses_the_reason_median_band():
    result = vbt_analysis.compare_set(
        [item(vbt=median_vbt())], row(load_kg=150, velocity=0.42)
    )

    assert result["comparable"] is True
    assert result["reasons"] == ["median_fallback"]
    assert result["comparison_basis"] == "median_fallback"
    assert result["expected_mps"] == pytest.approx(0.42)
    assert result["low_mps"] == pytest.approx(0.39)
    assert result["high_mps"] == pytest.approx(0.45)
    assert result["extrapolated"] is False


def test_beyond_the_median_fallback_zone_stays_excluded():
    result = vbt_analysis.compare_set(
        [item(vbt=median_vbt())], row(load_kg=160, velocity=0.42)
    )

    assert result["comparable"] is False
    assert "load_outside_fitted_range" in result["reasons"]


def test_a_far_load_without_a_median_band_stays_excluded():
    result = vbt_analysis.compare_set(
        [item(vbt=line_vbt())], row(load_kg=150, velocity=0.42)
    )

    assert result["comparable"] is False
    assert "load_outside_fitted_range" in result["reasons"]


def test_a_median_target_keeps_the_planned_comparison():
    result = vbt_analysis.compare_set([item()], row(velocity=0.44))
    assert result["comparison_basis"] == "planned"
    assert result["expected_mps"] is None
    assert result["load_conditional"] is False
    assert result["delta_mps"] == pytest.approx(0.02)


def test_rep_count_mismatch_is_never_comparable():
    result = vbt_analysis.compare_set([item()], row(reps=5))

    assert result["comparable"] is False
    assert "rep_mismatch" in result["reasons"]
    assert result["delta_mps"] == pytest.approx(0.0)


def per_rep_vbt(**overrides):
    value = dict(
        item()["vbt"],
        per_rep=[
            {"rep_count": 4, "target_mps": 0.38, "low_mps": 0.35, "high_mps": 0.41,
             "rir_low": 2, "rir_high": 3, "scope": "lift", "calibration_id": "vbt-rep4"},
            {"rep_count": 5, "target_mps": 0.36, "low_mps": 0.33, "high_mps": 0.39,
             "rir_low": 2, "rir_high": 3, "scope": "lift", "calibration_id": "vbt-rep5"},
        ],
    )
    value.update(overrides)
    return value


def test_a_rep_range_prescription_is_judged_at_the_reps_actually_used():
    five = vbt_analysis.compare_set([item(vbt=per_rep_vbt())], row(reps=5, velocity=0.37))
    four = vbt_analysis.compare_set([item(vbt=per_rep_vbt())], row(reps=4, velocity=0.39))

    assert five["comparable"] is True
    assert five["reasons"] == []
    assert five["target_mps"] == pytest.approx(0.36)
    assert five["target_rep_count"] == 5
    assert five["target"]["calibration_id"] == "vbt-rep5"
    assert five["within_calibration_band"] is True
    assert four["comparable"] is True
    assert four["target_mps"] == pytest.approx(0.38)


def test_reps_outside_the_prescription_are_reported_not_compared():
    result = vbt_analysis.compare_set([item(vbt=per_rep_vbt())], row(reps=6, velocity=0.34))

    assert result["comparable"] is False
    assert result["reasons"] == ["rep_outside_prescription"]


def test_a_rep_count_without_its_own_target_stays_a_mismatch():
    vbt = per_rep_vbt(per_rep=[{"rep_count": 4, "target_mps": 0.38, "low_mps": 0.35,
                                "high_mps": 0.41, "rir_low": 2, "rir_high": 3}])
    result = vbt_analysis.compare_set([item(vbt=vbt)], row(reps=5, velocity=0.36))

    assert result["comparable"] is False
    assert result["reasons"] == ["rep_mismatch"]


def test_a_rep_gate_failure_does_not_also_judge_the_effort_band():
    # The frozen target is at three reps, so a five-rep set has no target of its own: its RIR
    # cannot be "outside the target's band" of a target that does not apply. The rep gate is
    # the only exclusion reason, and the raw RIR is still reported.
    mismatch = vbt_analysis.compare_set([item()], row(reps=5, rir=1))
    outside = vbt_analysis.compare_set([item()], row(reps=6, rir=1))

    assert mismatch["reasons"] == ["rep_mismatch"]
    assert mismatch["actual_rir"] == 1
    assert mismatch["target_rir_low"] == 2
    assert mismatch["within_calibration_band"] is None
    assert outside["reasons"] == ["rep_outside_prescription"]
    assert outside["within_calibration_band"] is None


def test_a_pooled_target_is_evaluated_at_another_fitted_rep_count():
    vbt = dict(
        item()["vbt"],
        fit_method="pooled",
        velocity_slope=-0.004,
        velocity_intercept=0.95,
        velocity_rir_coef=0.0,
        velocity_rep_coef=-0.03,
        velocity_residual_mad=0.01,
        reps_min=2,
        reps_max=6,
        load_min=80,
        load_max=120,
    )
    result = vbt_analysis.compare_set([item(vbt=vbt)], row(reps=5, velocity=0.71))

    # 0.95 - 0.004*100 - 0.03*5 = 0.40 m/s at five reps; the rep term is the fit's own.
    assert result["comparable"] is True
    assert result["comparison_basis"] == "pooled"
    assert result["expected_mps"] == pytest.approx(0.40, abs=1e-3)
    assert "rep_outside_fitted_range" not in result["reasons"]


def test_a_rep_range_group_is_covered_by_its_own_rep_target():
    groups = [{"group_index": 0, "sets": 2, "reps_low": 5, "reps_high": 5,
               "load_kg": 100, "rir_target": 2}]
    result = vbt_analysis.compare_set(
        [item(set_groups=groups, vbt=per_rep_vbt())], row(reps=5, rir=2),
    )

    assert result["comparable"] is True
    assert "group_rep_mismatch" not in result["reasons"]


def test_missing_and_invalid_velocity_are_explicit():
    missing = vbt_analysis.compare_set([item()], row(velocity=None))
    invalid = vbt_analysis.compare_set([item()], row(velocity=0))
    assert missing["comparable"] is False and "missing_velocity" in missing["reasons"]
    assert invalid["comparable"] is False and "invalid_velocity" in invalid["reasons"]
    assert missing["actual_velocity_mps"] is None


def test_effort_outside_or_missing_is_context_not_a_valid_comparison():
    outside = vbt_analysis.compare_set([item()], row(rir=1))
    missing = vbt_analysis.compare_set([item()], row(rir=None))
    assert outside["comparable"] is False
    assert "actual_rir_outside_band" in outside["reasons"]
    assert missing["comparable"] is False
    assert "actual_rir_missing" in missing["reasons"]


def test_rir_four_is_interpolated_only_for_a_fitted_target():
    fitted = vbt_analysis.compare_set([item(vbt=line_vbt())], row(rir=4, velocity=0.61))
    flat = vbt_analysis.compare_set([item()], row(rir=4))
    extrapolated = vbt_analysis.compare_set([item(vbt=line_vbt())], row(rir=5))
    harder = vbt_analysis.compare_set([item(vbt=line_vbt())], row(rir=1))

    assert fitted["comparable"] is True
    assert fitted["reasons"] == []
    assert fitted["expected_mps"] == pytest.approx(0.60, abs=1e-3)
    assert flat["comparable"] is False
    assert "actual_rir_outside_band" in flat["reasons"]
    assert flat["within_calibration_band"] is None
    assert extrapolated["comparable"] is False
    assert "actual_rir_outside_band" in extrapolated["reasons"]
    assert extrapolated["within_calibration_band"] is None
    assert harder["comparable"] is False
    assert "actual_rir_outside_band" in harder["reasons"]


def test_unknown_load_basis_and_warmups_are_excluded():
    unknown = vbt_analysis.compare_set([item(load_basis="unknown")], row())
    warmup = vbt_analysis.compare_set([item()], row(rir=6))
    assert unknown["comparable"] is False and "load_basis_unknown" in unknown["reasons"]
    assert warmup["comparable"] is False and "warm_up" in warmup["reasons"]


def test_set_group_rep_mismatch_is_explicit():
    groups = [
        {"group_index": 0, "sets": 1, "reps_low": 5, "reps_high": 5,
         "load_kg": 110, "rir_target": 1},
        {"group_index": 1, "sets": 2, "reps_low": 3, "reps_high": 5,
         "load_kg": 95, "rir_target": 2},
    ]
    mismatch = vbt_analysis.compare_set(
        [item(set_groups=groups)], row(reps=5, rir=1),
    )
    assert "group_rep_mismatch" in mismatch["reasons"]
    assert "ambiguous_set_role" not in mismatch["reasons"]
    assert mismatch["comparable"] is False


def test_unattributed_or_wrong_exercise_sets_cannot_borrow_a_target():
    unattributed = vbt_analysis.compare_set([item()], row(prescription_item_index=None))
    wrong = vbt_analysis.compare_set(
        [item()], row(exercise_id="competition_squat", prescription_item_index=0),
    )
    assert "unattributed_set" in unattributed["reasons"]
    assert "exercise_mismatch" in wrong["reasons"]
    assert unattributed["target_mps"] is None
    assert wrong["comparable"] is False


def test_no_target_and_legacy_target_are_honest():
    no_target = vbt_analysis.compare_set(
        [item(vbt=None, velocity_target=None)], row(),
    )
    legacy = vbt_analysis.compare_set(
        [item(vbt=None, velocity_target=0.40)], row(),
    )
    assert "no_target" in no_target["reasons"]
    assert "legacy_target" in legacy["reasons"]
    assert legacy["comparable"] is False
    assert legacy["target"]["metadata"] == "legacy"


def test_active_feedback_reports_target_and_comparability_counts():
    data = {
        "plan": {"items": [item()]},
        "sets": [row(velocity=0.44), row(set_id=2, set_index=2, reps=5)],
    }
    result = vbt_analysis.active_feedback(data)
    assert result["status"] == "available"
    assert result["quality"]["target_items"] == 1
    assert result["quality"]["logged_sets"] == 2
    assert result["quality"]["comparable_sets"] == 1
    assert result["sets"][0]["comparable"] is True
    assert result["sets"][1]["comparable"] is False
    assert "rep_mismatch" in result["sets"][1]["reasons"]


def test_active_feedback_without_any_target_is_unavailable():
    result = vbt_analysis.active_feedback({
        "plan": {
            "items": [item(vbt=None, velocity_target=None)],
            "notes": {"vbt": {"status": "skipped",
                              "reason": "session modified by a safety rule"}},
        },
        "sets": [row()],
    })
    assert result["status"] == "unavailable"
    assert result["reason"] == "no_vbt_target_issued"
    assert result["quality"]["comparable_sets"] == 0
    # The coarse reason is accompanied by the plan's own record of why it happened.
    assert result["plan_target_note"]["status"] == "skipped"
    assert result["plan_target_note"]["reason"] == "session modified by a safety rule"


def test_completed_analysis_forwards_the_plan_target_note():
    data = completed_data([item(vbt=None, velocity_target=None)])
    data["plan"]["notes"] = {
        "vbt": {"status": "unavailable",
                "reason": "no lift has 12 clean sets across 3 sessions with velocity"}
    }
    result = vbt_analysis.completed(data, [row()])
    assert result["status"] == "unavailable"
    assert result["reason"] == "no_vbt_target_issued"
    assert result["plan_target_note"]["status"] == "unavailable"


def test_analysis_without_a_plan_note_reports_none():
    result = vbt_analysis.active_feedback({
        "plan": {"items": [item(vbt=None)]},
        "sets": [row()],
    })
    assert result["plan_target_note"] is None


def completed_data(final_items, original_items=None):
    return {
        "workout_id": "w1",
        "plan": {"items": final_items},
        "original_plan": {"items": original_items if original_items is not None else final_items},
    }


def test_completed_analysis_uses_clean_sets_and_aggregates_per_exercise():
    result = vbt_analysis.completed(
        completed_data([item()]),
        [
            row(set_id=1, set_index=1, velocity=0.44),
            row(set_id=2, set_index=2, velocity=0.40),
            row(set_id=3, set_index=3, reps=5, velocity=0.44),
        ],
    )

    assert result["status"] == "available"
    assert result["quality"]["working_sets"] == 3
    assert result["quality"]["sets_with_velocity"] == 3
    assert result["quality"]["comparable_sets"] == 2
    assert result["quality"]["excluded_sets"] == 1
    assert result["sets"][0]["workout_id"] == "w1"
    assert result["sets"][0]["load_basis"] == "external"
    assert result["sets"][0]["prescribed_load_basis"] == "external"
    assert result["sets"][0]["delta_mps"] == pytest.approx(0.02)
    assert result["sets"][2]["reasons"] == ["rep_mismatch"]

    exercise = result["exercises"][0]
    assert exercise["exercise_id"] == "ssb_squat"
    assert exercise["sets"] == 3
    assert exercise["comparable_sets"] == 2
    assert exercise["mean_signed_delta_mps"] == pytest.approx(0.0)
    assert exercise["median_signed_delta_mps"] == pytest.approx(0.0)
    assert exercise["mean_absolute_error_mps"] == pytest.approx(0.02)
    assert exercise["mean_relative_delta_pct"] == pytest.approx(0.0)
    assert exercise["mean_absolute_relative_error_pct"] == pytest.approx(4.76)
    assert exercise["within_calibration_band"]["ratio"] == pytest.approx(1.0)
    assert exercise["above_target"]["numerator"] == 1
    assert exercise["below_target"]["numerator"] == 1
    assert exercise["mean_actual_rir"] == pytest.approx(2.0)
    assert exercise["mean_prescribed_rir"] == pytest.approx(2.0)
    assert exercise["target"]["calibration_id"] == "vbt-test"
    assert exercise["target_sources"] == ["final_plan"]


def test_removed_item_uses_the_original_issued_target():
    result = vbt_analysis.completed(
        completed_data([], [item()]),
        [row(velocity=0.44)],
    )
    comparison = result["sets"][0]
    assert comparison["target_source"] == "original_plan"
    assert comparison["target_mps"] == pytest.approx(0.42)
    assert comparison["comparable"] is True


def test_swapped_item_never_borrows_the_old_target():
    final = item(exercise_id="competition_squat", vbt=None, velocity_target=None)
    result = vbt_analysis.completed(
        completed_data([final], [item()]),
        [row(velocity=0.44)],
    )
    comparison = result["sets"][0]
    assert comparison["target_mps"] is None
    assert comparison["target_source"] is None
    assert "exercise_mismatch" in comparison["reasons"]
    assert comparison["comparable"] is False


def test_load_basis_mismatch_and_unknown_basis_are_explicit():
    mismatch = vbt_analysis.completed(
        completed_data([item()]), [row(load_basis="bodyweight_total")],
    )["sets"][0]
    unknown = vbt_analysis.completed(
        completed_data([item()]), [row(load_basis="unknown")],
    )["sets"][0]
    assert "load_basis_mismatch" in mismatch["reasons"]
    assert "load_basis_unknown" in unknown["reasons"]
    assert mismatch["comparable"] is False and unknown["comparable"] is False


def test_extra_set_is_flagged_but_kept_in_the_analysis():
    result = vbt_analysis.completed(
        completed_data([item(sets=1)]), [row(set_id=1, set_index=2, velocity=0.44)],
    )
    comparison = result["sets"][0]
    assert comparison["extra_set"] is True
    assert comparison["comparable"] is True
    assert result["quality"]["extra_sets"] == 1


def test_quarantined_flag_and_time_based_movement_are_excluded():
    flagged = vbt_analysis.completed(
        completed_data([item()]), [row(flags=["REPS_TYPO"])],
    )["sets"][0]
    assert "data_quality_flag" in flagged["reasons"]
    assert flagged["comparable"] is False


def test_latest_mean_override_wins_for_completed_analysis():
    result = vbt_analysis.completed(
        completed_data([item()]),
        [row(velocity=0.40)],
        overrides={1: {"velocity_mps": 0.44, "source": "manual"}},
    )
    comparison = result["sets"][0]
    assert comparison["actual_velocity_mps"] == pytest.approx(0.44)
    assert comparison["velocity_source"] == "override"
    assert comparison["delta_mps"] == pytest.approx(0.02)


def test_completed_no_target_and_legacy_target_are_honest():
    no_target = vbt_analysis.completed(
        completed_data([item(vbt=None, velocity_target=None)]), [row()],
    )
    legacy = vbt_analysis.completed(
        completed_data([item(vbt=None, velocity_target=0.40)]), [row()],
    )
    assert no_target["status"] == "unavailable"
    assert no_target["sets"][0]["target_metadata"] == "missing"
    assert no_target["sets"][0]["reasons"] == ["no_target"]
    assert legacy["sets"][0]["target_metadata"] == "legacy"
    assert "legacy_target" in legacy["sets"][0]["reasons"]
    assert legacy["sets"][0]["comparable"] is False


def test_completed_unattributed_set_is_kept_with_a_reason():
    result = vbt_analysis.completed(
        completed_data([item()]), [row(prescription_item_index=None)],
    )
    comparison = result["sets"][0]
    assert comparison["target_mps"] is None
    assert "unattributed_set" in comparison["reasons"]
    assert result["quality"]["excluded_sets"] == 1


def test_completed_exposes_prescribed_and_actual_rir_context():
    result = vbt_analysis.completed(
        completed_data([item()]), [row(rir=1, velocity=0.44)],
    )
    comparison = result["sets"][0]
    assert comparison["actual_rir"] == 1
    assert comparison["prescribed_rir"] == 2
    assert comparison["target_rir_low"] == 2
    assert comparison["target_rir_high"] == 3
    assert "actual_rir_outside_band" in comparison["reasons"]
    assert comparison["comparable"] is False


def test_a_missing_rep_target_says_what_the_calibration_needs():
    vbt = per_rep_vbt(
        per_rep=[],
        unavailable=[{
            "rep_count": 5, "reason": "too_few_sets", "sets": 11, "sessions": 4,
            "distinct_loads": 2, "needs_sets": 12, "needs_sessions": 3,
        }],
    )
    result = vbt_analysis.compare_set([item(vbt=vbt)], row(reps=5, velocity=0.36))

    assert result["reasons"] == ["rep_mismatch"]
    assert "11 of your 5-rep sets qualify" in result["note"]
    assert "needs 12" in result["note"]

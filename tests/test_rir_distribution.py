"""Per-lift working-set RIR distribution."""

from __future__ import annotations

import pytest
from test_prescribe import store_with

from strength_coach.features import rir_distribution


def test_distribution_counts_working_sets_and_guard_eligible_sets() -> None:
    rows = [
        {"Date": "2024-01-01", "Exercise": "Safety Squat Bar", "Weight_Used": "100",
         "RIR": "0", "Reps_Done": "3"},
        {"Date": "2024-01-01", "Exercise": "Safety Squat Bar", "Weight_Used": "100",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-01", "Exercise": "Safety Squat Bar", "Weight_Used": "100",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-01", "Exercise": "Lateral Raise", "Weight_Used": "10",
         "RIR": "4", "Reps_Done": "10"},
        {"Date": "2024-01-01", "Exercise": "Lateral Raise", "Weight_Used": "10",
         "RIR": "", "Reps_Done": "10"},
    ]
    with store_with(rows) as store:
        report = rir_distribution.report(
            store.connection, "2024-01-10", window_days=28,
        )

    by_id = {row["exercise_id"]: row for row in report["rows"]}
    squat = by_id["ssb_squat"]
    assert squat["total"] == 3
    assert squat["counts"]["0"] == 1
    assert squat["counts"]["2"] == 2
    assert squat["median_rir"] == 2
    assert squat["guard_eligible"] == 1
    assert squat["main_lift"] is True

    raise_row = by_id["lateral_raise"]
    assert raise_row["total"] == 2
    assert raise_row["counts"]["4"] == 1
    assert raise_row["counts"]["missing"] == 1
    assert raise_row["guard_eligible"] == 0


def test_distribution_window_excludes_old_sets() -> None:
    rows = [{"Date": "2024-01-01", "Exercise": "Safety Squat Bar",
             "Weight_Used": "100", "RIR": "0", "Reps_Done": "3"}]
    with store_with(rows) as store:
        report = rir_distribution.report(
            store.connection, "2024-02-10", window_days=28,
        )
    assert report["rows"] == []


def test_distribution_window_covers_exactly_the_configured_days() -> None:
    rows = [{"Date": "2024-01-01", "Exercise": "Safety Squat Bar",
             "Weight_Used": "100", "RIR": "0", "Reps_Done": "3"}]
    with store_with(rows) as store:
        included = rir_distribution.report(
            store.connection, "2024-01-28", window_days=28,
        )
        excluded = rir_distribution.report(
            store.connection, "2024-01-29", window_days=28,
        )
    assert included["from"] == "2024-01-01"
    assert [row["exercise_id"] for row in included["rows"]] == ["ssb_squat"]
    assert excluded["rows"] == []


def test_rir_buckets_use_the_shared_classifier() -> None:
    assert rir_distribution._bucket(5) == "5_plus"
    assert rir_distribution._bucket(6) == "missing"
    assert rir_distribution._bucket(10) == "missing"
    assert rir_distribution._bucket(2.6) == "3"
    assert rir_distribution._bucket(-1) == "missing"
    assert rir_distribution._bucket(None) == "missing"


def test_the_median_uses_valid_effort_rir_only() -> None:
    assert rir_distribution._median_rir([0, 2, 5, None, 6, 7, 2.6]) == 2.5
    assert rir_distribution._median_rir([None, 6]) is None


def test_distribution_rejects_an_out_of_range_window() -> None:
    with pytest.raises(ValueError, match="window_days"):
        rir_distribution.compute(None, "2024-01-10", window_days=3)

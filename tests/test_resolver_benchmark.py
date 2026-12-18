"""Small checks for the resolver benchmark helpers; the build timing is run by hand."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from strength_coach.prescribe import evaluator as evaluator_mod

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "resolver_benchmark_tool", ROOT / "tools" / "resolver_benchmark.py"
)
assert SPEC is not None and SPEC.loader is not None
benchmark = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(benchmark)


def test_percentile_uses_nearest_rank() -> None:
    assert benchmark._percentile([], 95) is None
    assert benchmark._percentile([1.0], 95) == 1.0
    assert benchmark._percentile([1, 2, 3, 4, 5], 50) == 3
    assert benchmark._percentile([1, 2, 3, 4, 5], 95) == 5
    assert benchmark._percentile(list(range(1, 11)), 95) == 10


def test_timed_reports_p95_and_runs() -> None:
    result = benchmark._timed(lambda: "ok", 4)
    assert result["runs"] == 4
    assert result["result"] == "ok"
    assert result["p50_s"] <= result["p95_s"] <= result["max_s"]


def test_build_counter_restores_the_evaluator_callable() -> None:
    original = evaluator_mod.build_prescription
    with benchmark._counted_build() as (count, set_enabled):
        assert evaluator_mod.build_prescription is not original
        set_enabled(True)
        assert count() == 0
    assert evaluator_mod.build_prescription is original


def test_from_view_counter_restores_the_engine_callable() -> None:
    original = benchmark.engine_mod.build_from_view
    with benchmark._counted_from_view() as (count, set_enabled):
        assert benchmark.engine_mod.build_from_view is not original
        set_enabled(True)
        assert count() == 0
    assert benchmark.engine_mod.build_from_view is original


def test_synthetic_fixture_has_a_session_target() -> None:
    store, _case, _base, _policy = benchmark._synthetic_fixture("straight")
    try:
        row = store.connection.execute(
            "SELECT max_session_minutes FROM athlete_profile "
            "ORDER BY effective_from DESC, profile_id DESC LIMIT 1"
        ).fetchone()
        assert row["max_session_minutes"] == benchmark.SYNTHETIC_MAX_SESSION_MINUTES
    finally:
        store.close()


def test_synthetic_measure_uses_the_production_entry(monkeypatch) -> None:
    calls: list[dict] = []

    class FakePrescription:
        notes = {
            "resolver": {
                "beam": {"evaluated": 2},
                "candidate_pools": {"squat_main": ("ssb_squat", "competition_squat")},
                "beam_config": {"width": 4},
            }
        }

    def fake_build(conn, **kwargs):
        calls.append(kwargs)
        return FakePrescription()

    monkeypatch.setattr(benchmark.engine_mod, "build_prescription", fake_build)
    result = benchmark._synthetic_measure(
        conn=object(),
        case={"intent": "off", "for_date": "2024-01-15", "session_type": "squat"},
        base=object(),
        policy=object(),
        runs=1,
        baseline_key=False,
    )
    assert len(calls) == 2
    assert all(call["use_resolver"] is True for call in calls)
    assert all(call["top_set_intent"] == "off" for call in calls)
    assert all(call["for_date"] == "2024-01-15" for call in calls)
    assert result["counts"]["finalist_evaluations"] == 2
    assert result["counts"]["candidate_count"] == 2
    assert result["counts"]["prescription_builds"] == 0

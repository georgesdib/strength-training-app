"""WP7b: the dwell variants change pool order without changing the safety gates."""

from __future__ import annotations

from strength_coach.prescribe import dwell_ab


def test_cap_is_canonical_and_seeded_variants_keep_known_history_first() -> None:
    rows = dwell_ab.ab.CASES["straight"]["rows"]
    cap = dwell_ab._run_variant("cap", "cap", 0.0, rows)
    drawn = dwell_ab._run_variant("cap_draw", "cap_draw", 1.0, rows)
    full = dwell_ab._run_variant("cap_draw_factor", "full", 1.0, rows)
    pure = dwell_ab._run_variant("pure_factor", "pure_factor", 0.0, rows)
    assert cap["pool"] == ["competition_squat", "ssb_squat"]  # canonical
    # Known-history ssb_squat precedes the never-done candidate in both
    # seeded variants (bounded-search feasibility guard).
    assert drawn["pool"][0] == "ssb_squat"
    assert full["pool"][0] == "ssb_squat"
    assert pure["pool"][0] == "competition_squat"
    assert all(row["feasible"] for row in (cap, drawn, full, pure))
    assert all(row["band_penalty"] == 0 for row in (cap, drawn, full, pure))
    assert all(row["time_over"] == 0.0 for row in (cap, drawn, full, pure))


"""Return-to-training calibration: enough data uses it, sparse data keeps fixed bands."""

from __future__ import annotations

import pandas as pd
import pytest

from strength_coach.features import continuity_calibration as cc


def frame(returns):
    rows = []
    for index, (gap, ratio) in enumerate(returns):
        start = pd.Timestamp("2024-01-01")
        rows.append({
            "exercise_id": f"lift_{index}",
            "date": start,
            "e1rm_kg": 100.0,
            "is_working_set": True,
        })
        rows.append({
            "exercise_id": f"lift_{index}",
            "date": start + pd.Timedelta(days=gap),
            "e1rm_kg": 100.0 * ratio,
            "is_working_set": True,
        })
    return pd.DataFrame(rows)


def config(**overrides):
    values = dict(
        enabled=True, apply=True, min_returns_per_band=3, min_total_returns=9,
        max_gap_days=365, min_ratio=0.5, max_ratio=1.5,
        bootstrap_samples=200, confidence=0.95, max_ci_width=0.15,
        factor_floor=0.85, allow_relax_fixed=True, seed=7,
    )
    values.update(overrides)
    return cc.CalibrationConfig(**values)


def compute(frame_value, config_value):
    return cc.compute(
        frame_value, short_days=14, medium_days=28, long_days=56,
        medium_multiplier=0.95, long_multiplier=0.90, config=config_value,
    )


def test_enough_returns_use_the_band_medians():
    returns = [(14, 0.98)] * 3 + [(28, 0.94)] * 3 + [(56, 0.90)] * 3
    result = compute(frame(returns), config())
    assert result.n_total == 9
    assert result.applied is True
    assert result.bands["short"].factor == 0.98
    assert result.bands["medium"].factor == 0.94
    assert result.bands["long"].factor == 0.90
    assert all(result.bands[b].status == "ok" for b in ("short", "medium", "long"))


def test_sparse_returns_keep_the_fixed_rule():
    returns = [(14, 0.98)] + [(28, 0.94)] + [(56, 0.90)]
    result = compute(frame(returns), config())
    assert result.n_total == 3
    assert result.applied is False
    assert result.bands["short"].factor == 1.0
    assert result.bands["medium"].factor == 0.95
    assert result.bands["long"].factor == 0.90
    assert all(result.bands[b].status == "insufficient" for b in result.bands)


def test_a_wide_interval_keeps_the_fixed_rule():
    returns = [(28, 0.85), (28, 1.05), (28, 0.90)] * 1
    result = compute(frame(returns), config(min_returns_per_band=3, min_total_returns=3,
                                            max_ci_width=0.01))
    assert result.bands["medium"].factor == 0.95
    assert result.bands["medium"].status == "uncertain"


FULL_YAML = """\
enabled: true
apply: true
min_returns_per_band: 5
min_total_returns: 12
max_gap_days: 365
min_ratio: 0.50
max_ratio: 1.50
bootstrap_samples: 1000
confidence: 0.95
max_ci_width: 0.15
factor_floor: 0.85
allow_relax_fixed: true  # comment
seed: 20261020
"""


def test_allow_relax_fixed_is_written_without_dropping_the_config(tmp_path):
    path = tmp_path / "continuity.yaml"
    path.write_text(FULL_YAML)
    cfg = cc.save_allow_relax_fixed(False, path=path)
    assert cfg.allow_relax_fixed is False
    text = path.read_text()
    assert "allow_relax_fixed: false" in text
    assert "enabled: true" in text
    assert "seed: 20261020" in text


def test_missing_config_key_fails_fast(tmp_path):
    # YAML is authoritative (schema v14): a partial document is a
    # configuration error, never a compiled-default fallback.
    path = tmp_path / "continuity.yaml"
    path.write_text(FULL_YAML.replace("max_ci_width: 0.15\n", ""))
    with pytest.raises(ValueError, match="max_ci_width"):
        cc.CalibrationConfig.load(path)


def test_relax_blocked_and_equals_fixed_are_distinct_statuses():
    # The core/checker stamp these typed statuses (schema v20):
    # a median above fixed with relaxation off is relax_blocked;
    # a median at fixed is equals_fixed. Neither applies a factor.
    import copy
    import json
    from pathlib import Path

    from strength_coach.prescribe import rust_validity

    fixture = json.loads(
        (
            Path(__file__).resolve().parents[1]
            / "rust" / "fixtures" / "session-input.json"
        ).read_text(encoding="utf-8")
    )

    def band(ratio: float, *, allow_relax: bool) -> dict:
        document = copy.deepcopy(fixture)
        rows = []
        set_id = 1
        for index in range(3):
            exercise = f"synthetic_return_{index}"
            document["history"]["e1rm_applicable"][exercise] = True
            for date, load in (("2026-01-05", 100.0), ("2026-02-09", 100.0 * ratio)):
                rows.append({
                    "set_id": set_id, "session_id": f"s{set_id}",
                    "exercise_id": exercise, "date": date,
                    "load_kg": load, "load_basis": "total", "reps": 5.0,
                    "rir": 2.0, "is_working_set": True, "flags": "",
                    "velocity_mps": None,
                })
                set_id += 1
        document["history"]["continuity_sets"] = rows
        policy = document["history"]["continuity_policy"]
        policy["min_returns_per_band"] = 3
        policy["min_total_returns"] = 3
        policy["allow_relax_fixed"] = allow_relax
        prepared = rust_validity.prepare_document(document)
        return prepared["modifiers"]["continuity_calibration"]["bands"]["medium"]

    fact = band(0.99, allow_relax=False)
    assert fact["status"] == "relax_blocked" and fact["factor"] is None

    fact = band(0.95, allow_relax=True)
    assert fact["status"] == "equals_fixed" and fact["factor"] is None

    fact = band(0.98, allow_relax=True)
    assert fact["status"] == "applied" and fact["factor"] == 0.98
    assert fact["n"] == 3 and fact["median"] == pytest.approx(0.98)


def test_bootstrap_interval_is_deterministic_for_a_seed():
    # SplitMix64 bootstrap (issue #98 PR 3): same seed, same interval,
    # in every implementation that restates the generator.
    returns = [(28, r) for r in (0.90, 0.92, 0.94, 0.96, 0.98, 1.00)]
    first = compute(frame(returns), config(min_returns_per_band=3, min_total_returns=3))
    second = compute(frame(returns), config(min_returns_per_band=3, min_total_returns=3))
    band = first.bands["medium"]
    assert (band.low, band.high) == (
        second.bands["medium"].low,
        second.bands["medium"].high,
    )
    assert band.low is not None and band.low <= band.median <= band.high

"""The workout-generation worked example must be an actual engine output.

The document is a user-facing explanation, but its numbers are still claims about the engine.
They previously drifted because they were hand-written. The renderer in
tools/workout_generation_example.py builds the example from a fixed synthetic fixture; this
test is the anti-drift contract, and the pinned assertions below also prove the renderer is
looking at a meaningful engine result rather than an empty run.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from test_prescribe import BASE_HISTORY

from tools import workout_generation_example as example

# The example is generated with shipped defaults (resolver on); the legacy
# fixed-template test default would build a different session.
pytestmark = pytest.mark.resolver_default

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "technical" / "methodology" / "WORKOUT-GENERATION.md"


def test_the_fixture_is_the_prescribe_base_history():
    assert example.load_fixture()["history"] == BASE_HISTORY


@pytest.fixture(scope="module")
def rendered_block() -> str:
    return example.render()


def test_the_documented_block_is_generated_from_the_engine(rendered_block):
    text = DOC.read_text(encoding="utf-8")
    assert example.extract(text) == rendered_block
    assert "<!-- END GENERATED WORKOUT EXAMPLE -->" in text


def test_the_example_pins_the_current_hinge_result():
    normal = example.build()

    assert normal.session_type == "hinge"
    assert normal.fallback_level == "full"
    assert normal.executable
    assert normal.notes["session_time"]["planned_minutes"] == 90
    assert [
        (item.exercise_id, item.sets, item.load_kg, item.rir_target)
        for item in normal.items
    ] == [
        ("broad_jump", 3, 0.0, None),  # seeded draw (seed 42) over power_jump
        ("trap_bar_deadlift", 4, 158.5, 2),
        ("bench_press_narrow", 4, 95.0, 2),
        ("pull_up", 4, 0.0, 2),
        ("dumbbell_row", 4, 30.0, 2),
        ("single_leg_db_rdl", 3, 20.0, 2),
        ("hip_thrust", 4, 60.0, 2),
        ("split_squat", 4, 30.0, 2),
        ("seated_cable_leg_curl", 4, 30.0, 2),
        ("dumbell_curl_alternating", 3, 12.0, 2),
    ]
    # The extra accessory and main-top-up sets come from the under-MEV rule, not
    # from the template; main-lift top-up is enabled by default in PR #107.
    assert "MOD-VOL-002" in next(
        item for item in normal.items if item.exercise_id == "dumbbell_row"
    ).rationale_refs
    assert any("one eligible set" in warning for warning in normal.warnings)


def test_the_example_block_round_trips(rendered_block):
    text = DOC.read_text(encoding="utf-8")
    assert example.replace(text, rendered_block) == text


def test_the_example_source_digest_is_stable(rendered_block):
    assert example.source_digest() == example.source_digest()
    assert rendered_block

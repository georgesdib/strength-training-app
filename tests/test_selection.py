"""Shadow exercise selection: deterministic ranking, filters, LLM validation."""

from __future__ import annotations

import yaml
from conftest import make_training

from strength_coach.prescribe import selection
from strength_coach.prescribe.selection import _preference
from strength_coach.rules import RuleContext
from strength_coach.store import db, importer, repositories
from strength_coach.utils import paths


def test_suitability_preference_uses_absent_field_defaults():
    assert _preference("ssb_squat", {}) == 0.5
    assert _preference("ssb_squat", {"ssb_squat": {}}) == 1.0
    assert _preference("ssb_squat", {"ssb_squat": {"will_do": False}}) == 0.5
    assert _preference("ssb_squat", {"ssb_squat": {"feels_bad": True}}) == 0.0


def store_with(rows=None):
    rows = rows or [
        {"Date": "2024-01-01", "Exercise": "Pull-ups (wide grip)", "Weight_Used": "0",
         "RIR": "2", "Reps_Done": "8"},
        {"Date": "2024-01-08", "Exercise": "Lat Pulldown", "Weight_Used": "60",
         "RIR": "2", "Reps_Done": "10"},
        {"Date": "2024-01-01", "Exercise": "Bench Press (narrow grip)", "Weight_Used": "90",
         "RIR": "2", "Reps_Done": "5"},
    ]
    training = make_training(rows)
    store = db.Store(":memory:")
    importer.import_export(
        store.connection, training,
        training_sha256=importer.sha256_frame(training),
    )
    return store


def pull_slot(rows):
    return next(row for row in rows if row.slot_id == "accessory_pull_up")


def test_the_slot_default_is_the_current_choice_and_suggestions_are_advisory():
    with store_with() as store:
        context = RuleContext.from_store(store.connection, end="2024-01-15")
        rows = selection.select(store.connection, context, "2024-01-15", "hinge",
                                include_different=True)
    slot = pull_slot(rows)
    assert slot.current == "pull_up"  # slot default, not most-recent member
    assert slot.suggested in {"pull_up", "lat_pulldown", "close_grip_pulldown"}
    assert slot.source == "python"
    # Widened in issue #113 stage 2 (+lat_isolation): five members.
    assert len(slot.candidates) == 5
    assert "close_grip_pulldown" in {c.exercise_id for c in slot.candidates}


def test_can_do_false_excludes_a_candidate():
    with store_with() as store:
        repositories.append_exercise_suitability(
            store.connection, exercise_id="lat_pulldown", rated_on="2024-01-01",
            can_do=False, will_do=False, feels_bad=False,
        )
        context = RuleContext.from_store(store.connection, end="2024-01-15")
        rows = selection.select(store.connection, context, "2024-01-15", "hinge",
                                include_different=True)
    slot = pull_slot(rows)
    assert "lat_pulldown" not in {c.exercise_id for c in slot.candidates}
    assert "pull_up" in {c.exercise_id for c in slot.candidates}


def test_squat_selection_ranks_collection_members_against_the_default():
    with store_with() as store:
        context = RuleContext.from_store(store.connection, end="2024-01-15")
        rows = selection.select(store.connection, context, "2024-01-15", "squat")
    squat = next(row for row in rows if row.slot_id == "squat_main")
    assert {"ssb_squat", "competition_squat"} <= {c.exercise_id for c in squat.candidates}


def test_power_slot_ranks_its_collection_and_has_tax_metadata():
    with store_with() as store:
        context = RuleContext.from_store(store.connection, end="2024-01-15")
        rows = selection.select(
            store.connection, context, "2024-01-15", "squat", include_different=True,
        )
    power = next(row for row in rows if row.slot_id == "power")
    assert power.current == "box_jump"
    assert {"box_jump", "broad_jump", "depth_jumps", "jump_squats"} == {
        c.exercise_id for c in power.candidates
    }
    assert power.current_tax is not None
    assert all(c.tax is not None for c in power.candidates)


def test_collections_are_keyed_by_name_not_session_slot():
    raw = yaml.safe_load(paths.config_dir("catalogue.v1.yaml").read_text(encoding="utf-8"))
    assert "squat_main" in raw["collections"]
    assert "slots" not in raw


def test_comparability_classes_and_default_filtering():
    cfg = selection.ComparisonConfig.load()
    assert cfg.classify("bench_press", "bench_press_pause")[0] == "B"
    assert cfg.classify("bench_press", "dumbbell_bench_press")[0] == "C"
    assert cfg.classify("ssb_squat", "competition_squat")[0] == "B"
    assert cfg.classify("ssb_squat", "front_squat")[0] == "C"
    assert cfg.classify("pull_up", "lat_pulldown")[0] == "C"
    assert cfg.classify("bench_press", "bench_press")[0] == "A"

    with store_with() as store:
        context = RuleContext.from_store(store.connection, end="2024-01-15")
        hidden = selection.select(store.connection, context, "2024-01-15", "hinge")
        shown = selection.select(store.connection, context, "2024-01-15", "hinge",
                                 include_different=True)
    hidden_slot = pull_slot(hidden)
    shown_slot = pull_slot(shown)
    # Current is the default pull_up; lat_pulldown is class C against it.
    assert "lat_pulldown" not in {c.exercise_id for c in hidden_slot.candidates}
    assert "lat_pulldown" in {c.exercise_id for c in shown_slot.candidates}
    assert any(c.comparison_class == "C" for c in shown_slot.candidates)

def test_history_context_is_display_only_and_not_scored():
    with store_with() as store:
        context = RuleContext.from_store(store.connection, end="2024-01-15")
        rows = selection.select(
            store.connection, context, "2024-01-15", "hinge", include_different=True,
        )
    slot = pull_slot(rows)
    candidate = next(c for c in slot.candidates if c.exercise_id == "lat_pulldown")
    assert candidate.history_context is not None
    assert candidate.history_context.status in {
        "insufficient", "below own recent median", "near own recent median",
        "above own recent median",
    }
    # The score reasons must not include the display-only context.
    assert not any("own recent median" in reason for reason in candidate.reasons)

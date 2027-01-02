"""Irritant links: a lift that provokes a region without loading it.

A low-bar squat does not train the shoulder, but the bar position can irritate it. These
tests pin the three properties that make that safe to encode:

* the clause is parsed and vocabulary-checked exactly like the load links;
* a provoked lift is excluded at any active reading, including a level 1;
* it is never exposure -- no tolerated-session evidence, no deload scope, no wire payload.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

import pytest
import yaml
from conftest import make_training

from strength_coach.features import injury_signal
from strength_coach.store import db, importer, repositories
from strength_coach.utils import exercises, paths

SESSIONS = [
    {"Date": "2024-01-08", "Exercise": "Competition Squat", "Weight_Used": "150",
     "RIR": "2", "Reps_Done": "3"},
]


@contextmanager
def store_with(rows=None):
    training = make_training(rows or SESSIONS)
    store = db.Store(":memory:")
    try:
        importer.import_export(
            store.connection, training,
            training_sha256=importer.sha256_frame(training),
        )
        yield store
    finally:
        store.close()


def log(conn, day, level, *, region="shoulder"):
    repositories.append_symptom(
        conn, logged_on=day, timing="pre_session", region=region, level=level,
    )


CONFIG = injury_signal.InjuryConfig.load()


def raw_config() -> dict:
    return yaml.safe_load(paths.config_dir("injuries.v1.yaml").read_text())


def test_the_low_bar_squat_is_a_shoulder_irritant_and_not_a_load():
    rule = CONFIG.regions["shoulder"]
    props = exercises.taxonomy().entities["competition_squat"]

    assert rule.weight("competition_squat", props) == 0
    assert injury_signal.irritant_exercises(rule) == ("competition_squat",)
    assert "competition_squat" not in injury_signal.linked_exercises(rule)
    assert "competition_squat" not in injury_signal.direct_linked_exercises(rule)


@pytest.mark.python_paths
def test_a_level_one_reading_excludes_the_irritant_but_keeps_pulling():
    with store_with() as store:
        log(store.connection, "2024-02-01", 1)
        signal = injury_signal.compute(store.connection, "2024-02-01", config=CONFIG)

    assert signal.region("shoulder").status == "active"
    excluded = injury_signal.excluded_exercises(signal)
    # A position does not scale with load, so the mild tier does not spare it.
    assert "competition_squat" in excluded
    # Direct loading is still excluded exactly as before.
    assert "bench_press" in excluded
    # An indirect link stays selectable at level 1 (DEC-INJURY-09).
    assert "pull_up" not in excluded


@pytest.mark.python_paths
def test_a_full_flare_excludes_the_irritant_too():
    with store_with() as store:
        log(store.connection, "2024-02-01", 3)
        signal = injury_signal.compute(store.connection, "2024-02-01", config=CONFIG)

    assert "competition_squat" in injury_signal.excluded_exercises(signal)


def test_a_clean_reading_excludes_nothing():
    with store_with() as store:
        log(store.connection, "2024-02-01", 0)
        signal = injury_signal.compute(store.connection, "2024-02-01", config=CONFIG)

    assert signal.region("shoulder").status != "active"
    assert "competition_squat" not in injury_signal.excluded_exercises(signal)


def test_a_provoked_lift_never_counts_as_regional_exposure():
    # The structural claim behind the exclusion: a low-bar squat is invisible to the exposure
    # model, so it can never earn shoulder "tolerated" evidence or widen the deload scope.
    with store_with() as store:
        taxonomy = exercises.taxonomy()
        shoulder = injury_signal.loaded_dates_for(
            store.connection, CONFIG.regions["shoulder"], "2024-01-01", "2024-02-01",
            taxonomy,
        )
        knee = injury_signal.loaded_dates_for(
            store.connection, CONFIG.regions["knee"], "2024-01-01", "2024-02-01",
            taxonomy,
        )

    assert shoulder == {}
    assert knee == {"2024-01-08": 2}


def test_the_irritant_is_exposed_without_becoming_a_load_link():
    with store_with() as store:
        log(store.connection, "2024-02-01", 1)
        signal = injury_signal.compute(store.connection, "2024-02-01", config=CONFIG)

    payload = signal.as_dict()["regions"]["shoulder"]
    # The client can say why the lift is gone...
    assert payload["irritant_exercises"] == ["competition_squat"]
    # ...without the load map or its evidence count changing.
    assert payload["linked_exercises"] == list(
        injury_signal.linked_exercises(CONFIG.regions["shoulder"])
    )
    assert "competition_squat" not in payload["linked_exercises"]


def test_an_unknown_irritant_exercise_is_rejected(tmp_path: Path):
    raw = raw_config()
    raw["regions"]["shoulder"]["links"]["irritants"] = {"exercises": ["not_a_lift"]}
    source = tmp_path / "injuries.yaml"
    source.write_text(yaml.safe_dump(raw))

    with pytest.raises(injury_signal.InjuryConfigError, match="unknown exercises"):
        injury_signal.InjuryConfig.load(source)


def test_an_irritants_only_region_validates(tmp_path: Path):
    # A region whose only job is excluding a provoking lift is coherent; requiring a load link
    # would force the false exposure claim this clause exists to avoid (DEC-INJURY-10).
    raw = raw_config()
    raw["regions"]["shoulder"]["links"]["direct"] = {}
    raw["regions"]["shoulder"]["links"]["indirect"] = {}
    source = tmp_path / "injuries.yaml"
    source.write_text(yaml.safe_dump(raw))

    rule = injury_signal.InjuryConfig.load(source).regions["shoulder"]
    assert injury_signal.irritant_exercises(rule) == ("competition_squat",)
    assert rule.weight("bench_press", {"pattern": "horizontal_push"}) == 0

"""Injury signals: per-region evidence for a review, never a clearance.

The properties that matter:
* the window and the tolerated-session requirement scale with prior flares;
* a loaded session counts as tolerated only when a reading after it shows no flare;
* regions are isolated, so a knee entry cannot drive the back rules;
* an unknown region is `unknown`, never "fine".
"""

from __future__ import annotations

import copy
import datetime as dt
from contextlib import contextmanager
from pathlib import Path

import pytest
from conftest import make_training

from strength_coach import settings_profile
from strength_coach.features import injury_signal
from strength_coach.rules import RuleContext
from strength_coach.store import db, importer, queries, repositories
from strength_coach.utils import config_io, exercises

SESSIONS = [
    {"Date": day, "Exercise": "Trap Bar Deadlift", "Weight_Used": "180",
     "RIR": "2", "Reps_Done": "3"}
    for day in ("2024-01-08", "2024-01-15", "2024-01-22", "2024-01-29")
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


def log(conn, day, level, *, region="low_back", settled=None, timing="pre_session"):
    repositories.append_symptom(
        conn, logged_on=day, timing=timing, region=region,
        level=level,
    )


CONFIG = injury_signal.InjuryConfig.load()


def test_no_symptom_data_is_unknown_not_fine():
    with store_with() as store:
        signal = injury_signal.compute(store.connection, "2024-03-01", config=CONFIG)

    assert signal.status == "unknown"
    assert signal.region("low_back").status == "unknown"
    assert signal.region("low_back").symptom_free_days is None
    assert "Not medical clearance" in signal.disclaimer


def test_every_configured_region_is_reported():
    with store_with() as store:
        signal = injury_signal.compute(store.connection, "2024-03-01", config=CONFIG)

    assert len(signal.as_dict()["regions"]) == 11


@pytest.mark.python_paths
def test_a_mild_flare_excludes_direct_links_only():
    with store_with() as store:
        log(store.connection, "2024-02-01", 1, region="low_back")
        signal = injury_signal.compute(
            store.connection, "2024-02-01", config=CONFIG
        )

    region = signal.region("low_back")
    assert region.status == "active"
    rule = CONFIG.regions["low_back"]
    assert injury_signal.excluded_exercises(signal) == frozenset(
        injury_signal.direct_linked_exercises(rule)
    )
    # A hinge loads the low back directly; a squat only indirectly, so it stays selectable
    # for the level-1 back tier to hold at RIR 2-4.
    assert "trap_bar_deadlift" in injury_signal.direct_linked_exercises(rule)
    assert "ssb_squat" not in injury_signal.excluded_exercises(signal)
    # The internal direct set must not widen the wire payload.
    assert "direct_exercises" not in region.as_dict()


@pytest.mark.python_paths
def test_a_full_flare_excludes_every_linked_lift():
    with store_with() as store:
        log(store.connection, "2024-02-01", 2, region="low_back")
        signal = injury_signal.compute(
            store.connection, "2024-02-01", config=CONFIG
        )

    rule = CONFIG.regions["low_back"]
    assert injury_signal.excluded_exercises(signal) == frozenset(
        injury_signal.linked_exercises(rule)
    )
    assert "ssb_squat" in injury_signal.excluded_exercises(signal)


def test_a_region_names_the_patterns_it_loads_not_just_canonical_lifts():
    # Curls are canonical now, but the region must still name the curl variants rather than
    # only pull-ups; this is what makes the biceps link useful after variant canonicalisation.
    rule = CONFIG.regions["biceps"]
    linked = injury_signal.linked_exercises(rule)
    assert "barbell_curl" in linked
    assert "dumbell_curl_alternating" in linked
    assert "pull_up" in linked                # vertical pulls do
    taxonomy = exercises.taxonomy()
    covered = {
        taxonomy.entities[i].get("pattern")
        for i in linked
        if not i.startswith("pattern:")
    }
    for pattern in rule.direct.patterns:
        assert pattern in covered or f"pattern:{pattern}" in linked


@pytest.mark.python_paths
def test_an_old_entry_is_insufficient():
    with store_with() as store:
        log(store.connection, "2024-01-01", 0)
        signal = injury_signal.compute(store.connection, "2024-03-01", config=CONFIG)

    assert signal.region("low_back").status == "insufficient"
    assert "days old" in signal.region("low_back").summary


@pytest.mark.python_paths
def test_review_needs_loaded_sessions_verified_after_the_load():
    with store_with() as store:
        conn = store.connection
        log(conn, "2024-01-02", 0)
        for day in ("2024-01-09", "2024-01-16", "2024-01-23", "2024-01-30"):
            log(conn, day, 0)  # the next reading after each session
        log(conn, "2024-02-28", 0)  # keeps the newest entry recent
        signal = injury_signal.compute(conn, "2024-03-01", config=CONFIG)

    region = signal.region("low_back")
    assert region.status == "review"
    assert region.symptom_free_days >= 28
    assert region.loaded_sessions >= 4
    assert region.tolerated_sessions >= 4
    assert region.unverified_sessions == 0
    assert region.recommendation is not None


def test_a_superseded_flare_does_not_disqualify_a_session():
    with store_with() as store:
        conn = store.connection
        log(conn, "2024-01-02", 0)
        log(conn, "2024-01-16", 2)
        log(conn, "2024-01-16", 0)  # correction; latest row wins inside the signal
        signal = injury_signal.compute(conn, "2024-03-01", config=CONFIG)

    region = signal.region("low_back")
    assert region.last_flare_on is None
    assert region.flared_sessions == 0


@pytest.mark.python_paths
def test_a_superseded_clean_row_no_longer_verifies_a_session():
    with store_with() as store:
        conn = store.connection
        log(conn, "2024-01-02", 0)
        log(conn, "2024-01-08", 0, timing="post_session")
        log(conn, "2024-01-08", 2, timing="post_session")
        signal = injury_signal.compute(conn, "2024-01-10", config=CONFIG)

    region = signal.region("low_back")
    assert region.tolerated_sessions == 0
    assert region.flared_sessions == 1


@pytest.mark.python_paths
def test_a_same_day_post_session_clean_reading_verifies_the_load():
    with store_with() as store:
        conn = store.connection
        log(conn, "2024-01-02", 0)
        log(conn, "2024-01-08", 0, timing="post_session")
        signal = injury_signal.compute(conn, "2024-01-10", config=CONFIG)

    region = signal.region("low_back")
    assert region.loaded_sessions == 1
    assert region.tolerated_sessions == 1
    assert region.flared_sessions == 0


@pytest.mark.python_paths
def test_a_same_day_post_session_flare_is_flared_not_tolerated():
    with store_with() as store:
        conn = store.connection
        log(conn, "2024-01-02", 0)
        log(conn, "2024-01-08", 2, timing="post_session")
        signal = injury_signal.compute(conn, "2024-01-10", config=CONFIG)

    region = signal.region("low_back")
    assert region.loaded_sessions == 1
    assert region.tolerated_sessions == 0
    assert region.flared_sessions == 1


@pytest.mark.python_paths
def test_a_same_day_pre_session_flare_is_symptomatic_load():
    with store_with() as store:
        conn = store.connection
        log(conn, "2024-01-02", 0)
        log(conn, "2024-01-08", 2)
        signal = injury_signal.compute(conn, "2024-01-10", config=CONFIG)

    region = signal.region("low_back")
    assert region.loaded_sessions == 1
    assert region.tolerated_sessions == 0
    assert region.symptomatic_load_sessions == 1
    assert region.flared_sessions == 0


@pytest.mark.python_paths
def test_a_loaded_session_with_no_following_reading_is_not_tolerated():
    # This is the difference between "I trained a lot" and "the loading was tolerated".
    with store_with() as store:
        conn = store.connection
        log(conn, "2024-01-02", 0)
        log(conn, "2024-03-01", 0)
        signal = injury_signal.compute(conn, "2024-03-01", config=CONFIG)

    region = signal.region("low_back")
    assert region.status == "monitoring"
    assert region.loaded_sessions == 4
    assert region.tolerated_sessions == 0
    assert region.unverified_sessions == 4


@pytest.mark.python_paths
def test_the_response_states_partition_loaded_dates():
    with store_with() as store:
        conn = store.connection
        log(conn, "2024-01-02", 0)
        log(conn, "2024-01-08", 0, timing="post_session")
        log(conn, "2024-01-15", 0, timing="post_session")
        signal = injury_signal.compute(conn, "2024-02-01", config=CONFIG)

    region = signal.region("low_back")
    assert region.loaded_sessions == 4
    assert (
        region.tolerated_sessions + region.flared_sessions
        + region.symptomatic_load_sessions + region.unverified_sessions
        == region.loaded_sessions
    )
    assert region.tolerated_sessions == 2
    assert region.unverified_sessions == 2


@pytest.mark.python_paths
def test_a_flare_resets_the_loaded_session_evidence():
    # A flare after a session means the app must not count that session as tolerated; in the
    # model it is also the new streak start, so only later loading counts.
    with store_with() as store:
        conn = store.connection
        log(conn, "2024-01-02", 0)
        log(conn, "2024-01-09", 0)
        log(conn, "2024-01-16", 2)  # flare the day after the 15 Jan session
        log(conn, "2024-03-01", 0)
        signal = injury_signal.compute(conn, "2024-03-01", config=CONFIG)

    region = signal.region("low_back")
    assert region.symptom_free_days == 45  # measured from the flare, not from the first entry
    assert region.loaded_sessions == 2      # only the 22 and 29 Jan sessions count
    assert region.tolerated_sessions == 0   # nothing was logged after them
    assert region.last_flare_on == "2024-01-16"


@pytest.mark.python_paths
def test_a_current_flare_makes_the_region_active():
    with store_with() as store:
        conn = store.connection
        log(conn, "2024-01-02", 0)
        log(conn, "2024-03-01", 2)
        signal = injury_signal.compute(conn, "2024-03-01", config=CONFIG)

    assert signal.region("low_back").status == "active"
    assert signal.status == "active"
    assert "low_back" in signal.active_regions
    assert signal.region("low_back").symptom_free_days == 0
    assert signal.region("low_back").recommendation is None


@pytest.mark.python_paths
def test_a_knee_entry_does_not_trigger_the_back_rules():
    with store_with() as store:
        conn = store.connection
        log(conn, "2024-01-10", 2, region="knee")
        context = RuleContext.from_store(conn, end="2024-01-10")
        signal = injury_signal.compute(conn, "2024-01-10", config=CONFIG)
        # The back modifier reads low_back only (DEC-SYMPTOM-03).
        assert queries.latest_symptom(conn, "2024-01-10") is None
        assert context.symptom_flare is None

    assert signal.region("low_back").status == "unknown"
    assert signal.region("knee").status == "active"
    assert signal.status == "active"


def test_the_window_and_the_requirement_scale_with_prior_flares():
    rule = CONFIG.regions["low_back"]
    assert (rule.window_days(0), rule.required_sessions(0)) == (28, 4)
    assert (rule.window_days(1), rule.required_sessions(1)) == (42, 6)
    assert (rule.window_days(2), rule.required_sessions(2)) == (56, 8)
    # Capped, so a long history does not demand an unbounded streak.
    assert rule.window_days(10) == 84
    assert rule.required_sessions(10) == 12


@pytest.mark.python_paths
def test_two_prior_flares_raise_the_bar_for_a_30_day_streak():
    with store_with(rows=[{"Date": "2024-01-05", "Exercise": "Trap Bar Deadlift"}]) as store:
        conn = store.connection
        log(conn, "2023-12-01", 2)
        log(conn, "2024-01-01", 2)  # the flare that ended the current streak
        for day in ("2024-01-06", "2024-01-08", "2024-01-10", "2024-01-12"):
            log(conn, day, 0)
        log(conn, "2024-01-30", 0)  # near the assessment date, so the entry is not stale
        signal = injury_signal.compute(conn, "2024-01-31", config=CONFIG)

    region = signal.region("low_back")
    assert region.prior_flares == 1
    assert region.window_days == 42
    assert region.symptom_free_days == 30
    # 30 clean days clears the base 28 but not the scaled 42.
    assert region.status == "monitoring"


@pytest.mark.python_paths
def test_curls_load_the_biceps_region():
    rows = [{"Date": "2024-01-08", "Exercise": "Barbell Curl", "Weight_Used": "30",
             "RIR": "2", "Reps_Done": "10"} for _ in range(2)]
    with store_with(rows=rows) as store:
        conn = store.connection
        log(conn, "2024-01-01", 0, region="biceps")
        signal = injury_signal.compute(conn, "2024-01-10", config=CONFIG)

    assert signal.region("biceps").loaded_sessions == 1
    assert signal.region("low_back").loaded_sessions == 0


def test_an_unknown_pattern_in_the_config_is_rejected(tmp_path: Path):
    path = tmp_path / "injuries.v1.yaml"
    path.write_text(
        "load_weights: {direct: 2, indirect: 1}\n"
        "regions:\n"
        "  knee:\n"
        "    links:\n"
        "      direct: {patterns: [not_a_real_pattern]}\n",
        encoding="utf-8",
    )
    with pytest.raises(injury_signal.InjuryConfigError, match="unknown exercise patterns"):
        injury_signal.InjuryConfig.load(path)


def test_an_unknown_exercise_id_in_the_config_is_rejected(tmp_path: Path):
    path = tmp_path / "injuries.v1.yaml"
    path.write_text(
        "load_weights: {direct: 2, indirect: 1}\n"
        "regions:\n"
        "  knee:\n"
        "    links:\n"
        "      direct: {exercises: [not_a_real_lift]}\n",
        encoding="utf-8",
    )
    with pytest.raises(injury_signal.InjuryConfigError, match="unknown exercises"):
        injury_signal.InjuryConfig.load(path)


def test_region_attribution_scope_is_required_and_boolean():
    raw, source = config_io.load_yaml("injuries")
    raw = copy.deepcopy(raw)
    del raw["regions"]["low_back"]["policy"]["attribution_scope"]
    with pytest.raises(
        injury_signal.InjuryConfigError,
        match=r"regions\.low_back\.policy\.attribution_scope",
    ):
        injury_signal.InjuryConfig.from_document(raw, source=source)

    raw["regions"]["low_back"]["policy"]["attribution_scope"] = "false"
    with pytest.raises(injury_signal.InjuryConfigError, match="must be a boolean"):
        injury_signal.InjuryConfig.from_document(raw, source=source)


def test_every_region_maps_some_exercise_and_enables_both_consumers():
    """All eleven regions are wired into the signal and the local deload.

    The flags exist so a region can be taken out of one consumer without code changes
    (DEC-SYMPTOM-06); the shipped matrix has both on for every region, and this test is what
    fails if that changes by accident.
    """
    config = injury_signal.InjuryConfig.load()
    taxonomy = exercises.taxonomy()
    assert len(config.regions) == 11
    for rule in config.regions.values():
        assert injury_signal.linked_exercises(rule, taxonomy), rule.region
        assert rule.signal_enabled is True, rule.region
        assert rule.deload_enabled is True, rule.region


def test_a_missing_config_file_says_unknown_rather_than_fine(tmp_path: Path):
    config = injury_signal.InjuryConfig.load(tmp_path / "absent.yaml")
    with store_with() as store:
        signal = injury_signal.compute(store.connection, "2024-03-01", config=config)

    assert signal.status == "unknown"
    assert "no injury regions" in signal.summary


# --- exposure maps (DEC-INJURY-08) -----------------------------------------

# The counts a mapping change moves. Pinned so config and the prose that quotes a number
# cannot drift apart again: LIM-78's "core covers N catalogue exercises" is this number.
REGION_EXPOSURE_COUNTS = {
    "biceps": 52,
    "core": 14,
    "forearm": 28,
    "hamstring": 40,
    "hip_groin": 61,
    "knee": 34,
    "low_back": 59,
    "lower_leg": 8,
    "quadriceps": 58,
    "shoulder": 47,
    "upper_back": 18,
}


def test_every_region_maps_the_documented_number_of_lifts():
    config = injury_signal.InjuryConfig.load()
    taxonomy = exercises.taxonomy()
    actual = {
        key: len(injury_signal.linked_exercises(rule, taxonomy))
        for key, rule in config.regions.items()
    }
    assert actual == REGION_EXPOSURE_COUNTS


def test_biceps_counts_pressing_as_an_indirect_elbow_exposure_only():
    config = injury_signal.InjuryConfig.load()
    rule = config.regions["biceps"]
    assert set(rule.direct.patterns) == {"elbow_flexion", "vertical_pull", "horizontal_pull"}
    assert set(rule.indirect.patterns) == {
        "triceps_extension", "horizontal_push", "vertical_push", "horizontal_push_bw",
    }


def test_a_region_removed_from_a_family_stops_reaching_that_family():
    # A core symptom must not scope squat or hinge work (INJURY-CONFIG §3.2).
    config = injury_signal.InjuryConfig.load()
    core = config.regions["core"]
    linked = set(core.direct.patterns) | set(core.indirect.patterns)
    assert not linked & {"squat", "squat_unilateral", "hinge", "hinge_unilateral"}


def test_an_indirect_only_region_validates(tmp_path):
    import yaml

    from strength_coach.utils import paths

    raw = yaml.safe_load(paths.config_dir("injuries.v1.yaml").read_text())
    raw["regions"]["biceps"]["links"]["direct"] = {}
    source = tmp_path / "injuries.yaml"
    source.write_text(yaml.safe_dump(raw))

    config = injury_signal.InjuryConfig.load(source)
    rule = config.regions["biceps"]
    assert not rule.direct.patterns
    assert rule.indirect.patterns
    assert rule.weight("bench_press", {"pattern": "horizontal_push"}) == 1


def test_a_region_with_no_links_at_all_still_fails(tmp_path):
    import yaml

    from strength_coach.utils import paths

    raw = yaml.safe_load(paths.config_dir("injuries.v1.yaml").read_text())
    raw["regions"]["biceps"]["links"]["direct"] = {}
    raw["regions"]["biceps"]["links"]["indirect"] = {}
    source = tmp_path / "injuries.yaml"
    source.write_text(yaml.safe_dump(raw))

    with pytest.raises(
        injury_signal.InjuryConfigError, match="no direct, indirect or irritant"
    ):
        injury_signal.InjuryConfig.load(source)

@pytest.mark.python_paths
def test_a_continuation_reading_does_not_reset_the_episode():
    # A flare logged on the following day continues the same episode: it must not zero the
    # loaded evidence or count as a prior flare (DEC-SYMPTOM-09).
    with store_with() as store:
        conn = store.connection
        log(conn, "2024-01-08", 1, timing="post_session")
        log(conn, "2024-01-09", 1)
        region = injury_signal.compute(
            conn, "2024-01-10", config=CONFIG
        ).region("low_back")

    assert region.prior_flares == 0
    assert region.loaded_sessions == 1
    assert region.flared_sessions == 1


@pytest.mark.python_paths
def test_a_clear_reading_between_flares_starts_a_new_episode():
    with store_with() as store:
        conn = store.connection
        log(conn, "2024-01-08", 1)
        log(conn, "2024-01-09", 0)
        log(conn, "2024-01-15", 1)
        region = injury_signal.compute(
            conn, "2024-01-16", config=CONFIG
        ).region("low_back")

    assert region.prior_flares == 1
    assert region.window_days == CONFIG.regions["low_back"].window_days(1)


def _core_context(*, active=()) -> dict:
    return {
        "schema_version": 25,
        "block_week": 1,
        "dup": None,
        "competition_window": "none",
        "active_injury_regions": list(active),
        "back_flare": None,
    }


def _enable_rust(conn) -> None:
    settings_profile.save(
        conn,
        set_values={"rust_resolver.enabled": True},
        effective_from="2000-01-01",
    )


def test_flag_on_active_regions_come_from_the_core(monkeypatch):
    from strength_coach.prescribe import rust_context

    monkeypatch.setattr(
        rust_context,
        "read_only_context",
        lambda conn, day: _core_context(active=["low_back"]),
    )
    with store_with() as store:
        _enable_rust(store.connection)
        signal = injury_signal.compute(store.connection, "2024-03-01")
    region = signal.region("low_back")
    assert region.status == injury_signal.STATUS_ACTIVE
    assert "Rust core policy" in region.summary


def test_flag_on_filters_readings_recorded_after_the_date(monkeypatch):
    from strength_coach.prescribe import rust_context

    monkeypatch.setattr(
        rust_context, "read_only_context", lambda conn, day: _core_context()
    )
    on_date = (dt.date.today() - dt.timedelta(days=30)).isoformat()
    with store_with() as store:
        conn = store.connection
        log(conn, on_date, 2)
        _enable_rust(conn)
        region = injury_signal.compute(conn, on_date).region("low_back")
    assert region.status == injury_signal.STATUS_UNKNOWN
    assert region.latest_level is None


def test_flag_on_reuses_a_supplied_core_context(monkeypatch):
    from strength_coach.prescribe import rust_context

    monkeypatch.setattr(
        rust_context,
        "read_only_context",
        lambda conn, day: pytest.fail("compute must reuse the supplied core context"),
    )
    with store_with() as store:
        _enable_rust(store.connection)
        signal = injury_signal.compute(
            store.connection,
            dt.date.today().isoformat(),
            core_context=_core_context(active=["low_back"]),
        )
    assert signal.region("low_back").status == injury_signal.STATUS_ACTIVE


def test_flag_on_core_not_active_downgrades_python_active(monkeypatch):
    from strength_coach.prescribe import rust_context

    monkeypatch.setattr(
        rust_context, "read_only_context", lambda conn, day: _core_context()
    )
    today = dt.date.today().isoformat()
    with store_with() as store:
        conn = store.connection
        log(conn, today, 2)
        _enable_rust(conn)
        region = injury_signal.compute(conn, today).region("low_back")
    assert region.status == injury_signal.STATUS_MONITORING
    assert "no active flare under Rust core policy" in region.summary

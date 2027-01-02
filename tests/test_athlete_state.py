"""Athlete state (DATA-MODEL §11): constraints, suitability, symptoms.

The acceptance criteria for this phase are about *effect*, not storage: a stored hard
constraint must veto a proposed exercise deterministically, a suitability rating must be
surfaced rather than silently ignored, and an unrecorded state must read as unknown rather
than as permission.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager

import pytest
from conftest import make_training

from strength_coach import cli
from strength_coach.domain.athlete_state import suitability_values
from strength_coach.prescribe import build_prescription
from strength_coach.store import db, importer, queries, repositories

ROWS = [
    {"Date": "2024-01-01", "Exercise": "Trap Bar Deadlift", "Weight_Used": "150",
     "RIR": "2", "Reps_Done": "3"},
    {"Date": "2024-01-01", "Exercise": "Bench Press (narrow grip)", "Weight_Used": "90",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-01-01", "Exercise": "Lateral Raise", "Weight_Used": "12.5", "RIR": "2",
     "Reps_Done": "10"},
    {"Date": "2024-01-01", "Exercise": "Split Squat", "Weight_Used": "30", "RIR": "3",
     "Reps_Done": "8"},
    {"Date": "2024-01-01", "Exercise": "Dumbbell Row", "Weight_Used": "30", "RIR": "2",
     "Reps_Done": "10"},
    {"Date": "2024-01-01", "Exercise": "Seated Cable Leg Curl", "Weight_Used": "30", "RIR": "2",
     "Reps_Done": "10"},
    # DEC-PROGRAMME-12: the hinge accessories need a starting load.
    {"Date": "2024-01-01", "Exercise": "Hip Thrust", "Weight_Used": "60", "RIR": "2",
     "Reps_Done": "8"},
    {"Date": "2024-01-01", "Exercise": "Single Leg DB RDL", "Weight_Used": "20", "RIR": "2",
     "Reps_Done": "8"},
    # Issue #72: the accessory_optional default needs a starting load too.
    {"Date": "2024-01-01", "Exercise": "Dumbell Curl (alternating)", "Weight_Used": "12",
     "RIR": "2", "Reps_Done": "10"},
]


@contextmanager
def store_with(rows=ROWS):
    training = make_training(rows)
    store = db.Store(":memory:")
    try:
        importer.import_export(
            store.connection, training,
            training_sha256=importer.sha256_frame(training),
        )
        yield store
    finally:
        store.close()


def add_profile(conn, *, effective_from="2026-10-17", block_start=None):
    repositories.append_athlete_profile(
        conn,
        effective_from=effective_from,
        sessions_per_week_target=3,
        max_session_minutes=90,
        block_start_date=block_start,
    )


# --- storage ---------------------------------------------------------------


def seed_db(path):
    """Seed a file-backed store with synthetic data.

    These tests exercise `state`/`block` wiring, not the import pipeline; importing the real
    export here made them private-data tests in disguise (about 60 s each).
    """
    store = db.Store(path)
    training = make_training(ROWS)
    importer.import_export(
        store.connection, training,
        training_sha256=importer.sha256_frame(training),
    )
    store.close()


def test_the_five_tables_exist():
    with db.Store(":memory:") as store:
        tables = set(store.tables())
    assert {
        "athlete_profile", "athlete_constraint", "exercise_suitability",
        "metric_definition", "symptom_log",
    } <= tables


def test_latest_profile_wins_and_history_is_kept():
    with db.Store(":memory:") as store:
        conn = store.connection
        add_profile(conn, effective_from="2026-10-17")
        add_profile(conn, effective_from="2026-11-01", block_start="2026-11-01")
        assert queries.athlete_profile(conn)["effective_from"] == "2026-11-01"
        count = conn.execute("SELECT COUNT(*) c FROM athlete_profile").fetchone()["c"]
        assert count == 2

        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE athlete_profile SET max_session_minutes = 60")


def test_suitability_absent_fields_use_the_documented_defaults():
    assert suitability_values({}) == {
        "can_do": True, "will_do": True, "feels_bad": False,
    }
    assert suitability_values({"feels_bad": True}) == {
        "can_do": True, "will_do": True, "feels_bad": True,
    }
    assert suitability_values({"can_do": False, "will_do": None}) == {
        "can_do": False, "will_do": True, "feels_bad": False,
    }


def test_suitability_latest_rating_wins():
    with db.Store(":memory:") as store:
        conn = store.connection
        repositories.append_exercise_suitability(
            conn, exercise_id="split_squat", rated_on="2024-01-01",
            can_do=True, will_do=True, feels_bad=False,
        )
        repositories.append_exercise_suitability(
            conn, exercise_id="split_squat", rated_on="2024-06-01",
            can_do=True, will_do=False, feels_bad=True,
        )
        ratings = queries.exercise_suitability(conn)
        assert ratings["split_squat"]["will_do"] == 0
        assert ratings["split_squat"]["rated_on"] == "2024-06-01"


# --- constraint effects ----------------------------------------------------


@pytest.mark.python_paths
def test_hard_exclude_vetoes_the_prescription():
    with store_with() as store:
        conn = store.connection
        add_profile(conn)
        repositories.append_athlete_constraint(
            conn, kind="contraindication", region="low_back", severity="hard_exclude",
            forbidden_exercises=["trap_bar_deadlift"],
        )
        prescription = build_prescription(conn, for_date="2024-02-01")

    assert not prescription.executable
    assert any(issue.startswith("CONSTRAINT_VETO:trap_bar_deadlift") for issue in prescription.issues)


@pytest.mark.python_paths
def test_a_forbidden_pattern_also_vetoes():
    with store_with() as store:
        conn = store.connection
        add_profile(conn)
        repositories.append_athlete_constraint(
            conn, kind="contraindication", region="low_back", severity="hard_exclude",
            forbidden_patterns=["hinge"],
        )
        prescription = build_prescription(conn, for_date="2024-02-01")

    assert any("CONSTRAINT_VETO" in issue for issue in prescription.issues)


@pytest.mark.python_paths
def test_cannot_do_vetoes_but_will_not_do_only_warns():
    with store_with() as store:
        conn = store.connection
        add_profile(conn)
        repositories.append_exercise_suitability(
            conn, exercise_id="split_squat", rated_on="2024-01-15",
            can_do=True, will_do=False, feels_bad=False,
        )
        prescription = build_prescription(conn, for_date="2024-02-01")

    # A preference is surfaced, never silently dropped and never treated as a safety veto.
    assert prescription.executable
    assert any("split_squat" in warning for warning in prescription.warnings)


def test_unrecorded_state_reads_as_unknown_not_as_permission():
    with store_with() as store:
        prescription = build_prescription(store.connection, for_date="2024-02-01")

    assert any("athlete state not recorded" in warning for warning in prescription.warnings)
    assert prescription.notes["constraints"] == "none_recorded"


# --- CLI -------------------------------------------------------------------


def test_state_import_and_show(tmp_path, capsys):
    path = tmp_path / "coach.db"
    seed_db(path)
    state = tmp_path / "state.yaml"
    state.write_text(
        """
profile:
  effective_from: "2026-10-17"
  sessions_per_week_target: 3
  max_session_minutes: 90
constraints:
  - kind: injury
    region: low_back
    severity: monitor
    since: "2026-06"
suitability:
  rated_on: "2026-10-17"
  exercises:
    split_squat: {can_do: true, will_do: false, feels_bad: false}
""".strip(),
        encoding="utf-8",
    )
    assert cli.main(["--db", str(path), "state", "--import", str(state)]) == 0
    out = capsys.readouterr().out
    assert "sessions/week       3" in out
    assert "will not do         ['split_squat']" in out

    # Importing again is refused rather than silently duplicating state.
    assert cli.main(["--db", str(path), "state", "--import", str(state)]) == 2


def test_state_import_rejects_removed_profile_fields(tmp_path, capsys):
    path = tmp_path / "coach.db"
    seed_db(path)
    state = tmp_path / "state.yaml"
    state.write_text(
        'profile:\n  effective_from: "2026-10-17"\n  focus_lifts: [ssb_squat]\n',
        encoding="utf-8",
    )
    assert cli.main(["--db", str(path), "state", "--import", str(state)]) == 2
    assert "profile no longer stores focus_lifts" in capsys.readouterr().out


def test_block_start_declares_week_one_and_reset_replaces_it(tmp_path, capsys):
    path = tmp_path / "coach.db"
    seed_db(path)
    state = tmp_path / "state.yaml"
    state.write_text(
        'profile:\n  effective_from: "2026-10-17"\n',
        encoding="utf-8",
    )
    cli.main(["--db", str(path), "state", "--import", str(state)])
    capsys.readouterr()

    assert cli.main(["--db", str(path), "block", "--date", "2026-11-02"]) == 0
    store = db.Store(path)
    try:
        assert queries.athlete_profile(store.connection)["block_start_date"] == "2026-11-02"
    finally:
        store.close()

    # A second start is refused unless it is an explicit reset.
    assert cli.main(["--db", str(path), "block", "--date", "2026-12-01"]) == 2
    assert cli.main(["--db", str(path), "block", "--date", "2026-12-01", "--force"]) == 0
    store = db.Store(path)
    try:
        assert queries.athlete_profile(store.connection)["block_start_date"] == "2026-12-01"
    finally:
        store.close()


# --- constraint lifecycle (DEC-STATE-04) -----------------------------------


def test_a_replacement_retires_the_rule_it_supersedes():
    with db.Store(":memory:") as store:
        conn = store.connection
        first = repositories.append_athlete_constraint(
            conn, kind="injury", region="low_back", severity="hard_exclude",
            forbidden_exercises=["trap_bar_deadlift"], since="2026-01-01",
        )
        second = repositories.append_athlete_constraint(
            conn, kind="injury", region="low_back", severity="monitor",
            forbidden_exercises=["trap_bar_deadlift"], since="2026-06-01",
            supersedes=first,
        )
        current = queries.athlete_constraints(conn)
        assert [row["constraint_id"] for row in current] == [second]
        # The replaced row is history, not a deletion.
        assert [row["constraint_id"] for row in queries.athlete_constraint_history(conn)] == [
            second, first,
        ]
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM athlete_constraint WHERE constraint_id = ?", (first,))


def test_a_retired_constraint_stops_applying_and_keeps_its_history():
    """A retirement ends the rule only from the day it was recorded (DEC-STATE-04).

    The tombstone is an act with no declared onset, so the append day is the one date that
    can bound it. It must not rewrite the days before it: the 2024 prescription still saw the
    hard exclusion that was in force then.
    """
    with store_with() as store:
        conn = store.connection
        add_profile(conn)
        first = repositories.append_athlete_constraint(
            conn, kind="contraindication", region="low_back", severity="hard_exclude",
            forbidden_exercises=["trap_bar_deadlift"],
        )
        assert not build_prescription(conn, for_date="2024-02-01").executable

        tombstone = repositories.retire_athlete_constraint(conn, first, evidence="settled")
        assert tombstone != first
        recorded_on = str(
            conn.execute(
                "SELECT created_at FROM athlete_constraint WHERE constraint_id = ?",
                (tombstone,),
            ).fetchone()[0]
        )[:10]
        assert recorded_on
        # On and after the retirement day the chain is ended...
        assert queries.athlete_constraints(conn, as_of=recorded_on) == []
        # ...but the years before it still see the rule the retirement ended.
        assert [
            row["constraint_id"]
            for row in queries.athlete_constraints(conn, as_of="2024-02-01")
        ] == [first]
        assert not build_prescription(conn, for_date="2024-02-01").executable
        assert len(queries.athlete_constraint_history(conn)) == 2


def test_a_replacement_ends_its_predecessor_only_from_its_effective_date():
    """The audit-trail bug: a June replacement must not clear a May hard exclusion."""
    with db.Store(":memory:") as store:
        conn = store.connection
        first = repositories.append_athlete_constraint(
            conn, kind="injury", region="low_back", severity="hard_exclude",
            forbidden_exercises=["trap_bar_deadlift"], since="2026-01-01",
        )
        second = repositories.append_athlete_constraint(
            conn, kind="injury", region="low_back", severity="monitor",
            forbidden_exercises=["trap_bar_deadlift"], since="2026-06-01",
            supersedes=first,
        )
        may = queries.athlete_constraints(conn, as_of="2026-05-31")
        assert [(row["constraint_id"], row["severity"]) for row in may] == [
            (first, "hard_exclude"),
        ]
        assert [
            row["constraint_id"]
            for row in queries.athlete_constraints(conn, as_of="2026-06-01")
        ] == [second]
        # The replacement has not reached the later date yet: the predecessor is still the
        # rule in force, so it is not silently absent from the chain.
        assert [
            row["constraint_id"]
            for row in queries.athlete_constraints(conn, as_of="2026-05-31")
        ] != [second]


def test_a_supersession_chain_resolves_each_era():
    """Walking the whole chain matters, not only the leaf: each row owns its own era."""
    with db.Store(":memory:") as store:
        conn = store.connection
        first = repositories.append_athlete_constraint(
            conn, kind="injury", region="knee", severity="monitor", since="2026-01-01",
        )
        second = repositories.append_athlete_constraint(
            conn, kind="injury", region="knee", severity="hard_exclude", since="2026-03-01",
            supersedes=first,
        )
        third = repositories.append_athlete_constraint(
            conn, kind="injury", region="knee", severity="caution", since="2026-06-01",
            supersedes=second,
        )

        def at(day):
            return [row["constraint_id"] for row in queries.athlete_constraints(
                conn, as_of=day
            )]

        assert at("2026-02-01") == [first]
        assert at("2026-04-01") == [second]
        assert at("2026-07-01") == [third]


@pytest.mark.python_paths
def test_a_replacement_does_not_rewrite_a_historical_prescription():
    """The engine and the audit trail must agree: May still sees the hard exclusion."""
    with store_with() as store:
        conn = store.connection
        add_profile(conn)
        first = repositories.append_athlete_constraint(
            conn, kind="injury", region="low_back", severity="hard_exclude",
            forbidden_exercises=["trap_bar_deadlift"], since="2026-01-01",
        )
        repositories.append_athlete_constraint(
            conn, kind="injury", region="low_back", severity="monitor",
            forbidden_exercises=["trap_bar_deadlift"], since="2026-06-01",
            supersedes=first,
        )
        assert not build_prescription(conn, for_date="2026-05-01").executable
        assert build_prescription(conn, for_date="2026-06-02").executable


def test_a_chain_cannot_fork_and_a_tombstone_cannot_be_retired_again():
    with db.Store(":memory:") as store:
        conn = store.connection
        first = repositories.append_athlete_constraint(
            conn, kind="injury", region="knee", severity="monitor", since="2026-01-01",
        )
        repositories.append_athlete_constraint(
            conn, kind="injury", region="knee", severity="hard_exclude",
            since="2026-02-01", supersedes=first,
        )
        with pytest.raises(ValueError, match="already superseded"):
            repositories.append_athlete_constraint(
                conn, kind="injury", region="knee", severity="monitor",
                since="2026-03-01", supersedes=first,
            )
        with pytest.raises(ValueError, match="already superseded"):
            repositories.retire_athlete_constraint(conn, first)


@pytest.mark.python_paths
def test_a_constraint_that_began_later_does_not_rewrite_an_earlier_date():
    """The declared onset decides, so a new rule cannot retro-veto a past prescription."""
    with store_with() as store:
        conn = store.connection
        add_profile(conn)
        repositories.append_athlete_constraint(
            conn, kind="contraindication", region="low_back", severity="hard_exclude",
            forbidden_exercises=["trap_bar_deadlift"], since="2026-11-28",
        )
        assert build_prescription(conn, for_date="2024-02-01").executable
        assert not build_prescription(conn, for_date="2026-12-01").executable


def test_a_settled_constraint_no_longer_applies_after_the_day_it_settled():
    with db.Store(":memory:") as store:
        conn = store.connection
        repositories.append_athlete_constraint(
            conn, kind="injury", region="knee", severity="hard_exclude",
            since="2026-01-01", settled_on="2026-05-01",
        )
        assert [row["severity"] for row in queries.athlete_constraints(
            conn, as_of="2026-04-30")] == ["hard_exclude"]
        assert queries.athlete_constraints(conn, as_of="2026-05-01") == []


def test_constraint_dates_must_be_dates():
    with db.Store(":memory:") as store:
        conn = store.connection
        with pytest.raises(ValueError, match="since must be"):
            repositories.append_athlete_constraint(
                conn, kind="injury", region="knee", severity="monitor",
                since="last spring",
            )
        with pytest.raises(ValueError, match="settled_on must be"):
            repositories.append_athlete_constraint(
                conn, kind="injury", region="knee", severity="monitor",
                settled_on="2026-13-01",
            )
        # A month is accepted: a recalled onset is often only known to the month.
        repositories.append_athlete_constraint(
            conn, kind="injury", region="knee", severity="monitor", since="2026-06",
        )

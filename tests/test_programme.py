"""Rolling programme forecast and reactive deload."""

from __future__ import annotations

import datetime as dt
from contextlib import contextmanager

import pytest
from conftest import make_training

from strength_coach import cli
from strength_coach.features import breaks as breaks_feature
from strength_coach.features import deload as deload_feature
from strength_coach.features import programme
from strength_coach.prescribe import deload as deload_mod
from strength_coach.store import db, importer, repositories

ROWS = [
    {"Date": "2024-01-01", "Exercise": "Trap Bar Deadlift", "Weight_Used": "150",
     "RIR": "2", "Reps_Done": "3"},
    {"Date": "2024-01-01", "Exercise": "Bench Press (narrow grip)", "Weight_Used": "80",
     "RIR": "2", "Reps_Done": "5"},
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


def test_the_horizon_is_bounded_in_the_core():
    # DEC-PROGRAMME-09: the UI bounded weeks at 26; a direct call must not be able to start an
    # unbounded forecast (the CLI passes --weeks straight through).
    with store_with() as store:
        try:
            programme.build_programme(store.connection, weeks=27)
        except ValueError as exc:
            assert "between 1 and 26" in str(exc)
        else:
            raise AssertionError("27 weeks was accepted")


@pytest.mark.slow
def test_programme_is_a_weekday_abc_forecast_and_persists_nothing():
    with store_with() as store:
        before = store.connection.execute(
            "SELECT COUNT(*) AS c FROM prescription"
        ).fetchone()["c"]
        entries = programme.build_programme(
            store.connection, start="2024-01-02", weeks=2,
            per_week=3, start_session_type="squat",
        )
        after = store.connection.execute(
            "SELECT COUNT(*) AS c FROM prescription"
        ).fetchone()["c"]

    assert len(entries) == 6
    assert all(e.session_type in {"squat", "hinge", "bench_squat", "bench_hinge"} for e in entries)
    assert len({e.session_type for e in entries}) >= 3
    assert all(dt.date.fromisoformat(e.on_date).weekday() in (0, 2, 4) for e in entries)
    assert before == after == 0


def test_weekday_patterns_support_four_and_five_days():
    for per_week in (4, 5):
        dates = programme._dates(dt.date(2024, 1, 2), 1, per_week)
        assert len(dates) == per_week
        assert all(
            day.weekday() in programme.WEEKDAYS_BY_FREQUENCY[per_week] for day in dates
        )


@pytest.mark.slow
def test_programme_simulates_projected_sessions_for_the_budget():
    with store_with() as store:
        conn = store.connection
        repositories.append_athlete_profile(
            conn, effective_from="2024-01-01",
            volume_budget_enabled=True,
        )
        entries = programme.build_programme(
            conn, start="2024-01-02", weeks=1, per_week=3,
            start_session_type="squat",
        )
    panels = [entry.prescription.notes["volume_panel"] for entry in entries]
    assert all(entry.prescription.notes["volume_budget"]["enabled"] for entry in entries)
    assert all(panel["target"] > 0 for panel in panels)
    assert panels[1]["sessions_done"] > panels[0]["sessions_done"]


@pytest.mark.slow
def test_two_flaring_sessions_trigger_a_reactive_deload():
    rows = ROWS + [
        {"Date": "2024-01-03", "Exercise": "Trap Bar Deadlift", "Weight_Used": "150",
         "RIR": "2", "Reps_Done": "3"},
        {"Date": "2024-01-03", "Exercise": "Bench Press (narrow grip)", "Weight_Used": "80",
         "RIR": "2", "Reps_Done": "5"},
    ]
    with store_with(rows) as store:
        conn = store.connection
        for day in ("2024-01-01", "2024-01-03"):
            repositories.append_symptom(
                conn, logged_on=day, timing="pre_session", region="low_back",
                level=2,
            )
        entries = programme.build_programme(
            conn, start="2024-01-04", weeks=1, per_week=3, start_session_type="squat",
        )

    # An active flare is a fact about the athlete, not a first-day intervention: every
    # projected date carries the reactive deload until the evidence says it cleared.
    assert all(entry.deload_reason is not None for entry in entries)
    assert all(entry.deload_applied for entry in entries)
    assert all(
        entry.prescription.fallback_level == "fatigue_reduced" for entry in entries
    )
    assert all(
        "reactive deload" in " ".join(entry.prescription.warnings) for entry in entries
    )


@pytest.mark.slow
def test_a_forecast_entry_equals_a_freshly_built_prescription():
    # The forecast shares one history frame and one VBT calibration across entries for speed;
    # that must not change what building that date on its own would produce.
    from strength_coach.prescribe import build_prescription

    with store_with() as store:
        conn = store.connection
        entries = programme.build_programme(
            conn, start="2024-01-02", weeks=1, per_week=3, start_session_type="squat",
        )
        entry = entries[1]
        direct = build_prescription(
            conn, for_date=entry.on_date, session_type=entry.session_type,
            # Same presentation as the forecast build: a bare build defaults to
            # presentation "none" and carries no deload_evaluation note.
            deload_context=deload_feature.DeloadContext(presentation="forecast"),
            use_resolver=False,
        )

    assert entry.prescription.items == direct.items
    assert entry.prescription.warnings == direct.warnings
    # The forecast intentionally carries the simulated weekly panel; other notes must match.
    assert {k: v for k, v in entry.prescription.notes.items() if k != "volume_panel"} == {
        k: v for k, v in direct.notes.items() if k != "volume_panel"
    }


def test_a_forecast_on_an_empty_store_is_empty_not_a_crash():
    # A new athlete clicking "Build forecast" before importing must get a plan with unknown
    # loads, not a 500. The VBT calibration and the spinal-cost helper both assume columns
    # that an empty history does not carry.
    store = db.Store(":memory:")
    try:
        entries = programme.build_programme(
            store.connection, start="2024-01-02", weeks=1, per_week=3, start_session_type="squat",
        )
    finally:
        store.close()

    assert len(entries) == 3
    assert all(entry.prescription.items for entry in entries)
    assert not any(entry.prescription.executable for entry in entries)


@pytest.mark.slow
def test_programme_cli_prints_a_horizon(tmp_path, capsys):
    path = tmp_path / "coach.db"
    store = db.Store(path)
    training = make_training(ROWS)
    importer.import_export(
        store.connection, training,
        training_sha256=importer.sha256_frame(training),
    )
    store.close()

    assert cli.main(["--db", str(path), "programme", "--weeks", "1",
                     "--start", "2024-01-02", "--start-session-type", "squat"]) == 0
    out = capsys.readouterr().out
    assert "forecast only" in out
    assert "2024-01-03" in out
    assert "Day A" not in out  # column format, not prose


def test_start_session_type_can_force_bench_hinge():
    with store_with() as store:
        conn = store.connection
        forced = programme.build_programme(
            conn, start="2024-01-02", weeks=1, per_week=1,
            start_session_type="bench_hinge",
        )
        legacy = programme.build_programme(
            conn, start="2024-01-02", weeks=1, per_week=1, start_session_type="bench_squat",
        )
    assert forced[0].session_type == "bench_hinge"
    assert legacy[0].session_type == "bench_squat"


@pytest.mark.slow
def test_scheduled_deload_is_suggested_not_applied():
    with store_with() as store:
        conn = store.connection
        repositories.append_athlete_profile(
            conn, effective_from="2024-01-01",
            block_start_date="2024-01-01",
        )
        entries = programme.build_programme(
            conn, start="2024-02-05", weeks=1, per_week=3,
            start_session_type="squat",
        )

    assert all(entry.deload_suggestion for entry in entries)
    assert all(entry.deload_reason is None for entry in entries)
    assert all(entry.deload_applied is False for entry in entries)
    assert all("deload" not in entry.prescription.notes for entry in entries)
    assert all(
        entry.prescription.notes["deload_suggestion"]["trigger"] == "scheduled"
        for entry in entries
    )
    assert all(
        not any("MOD-DELOAD-001" in warning for warning in entry.prescription.warnings)
        for entry in entries
    )
    squat = next(
        item for entry in entries for item in entry.prescription.items
        if item.exercise_id == "ssb_squat"
    )
    assert squat.sets == 3
    assert squat.rir_target >= 2


def test_scheduled_deload_needs_an_anchor():
    with store_with() as store:
        entries = programme.build_programme(
            store.connection, start="2024-02-05", weeks=1, per_week=1,
            start_session_type="squat",
        )
    assert entries[0].deload_reason is None
    assert entries[0].deload_suggestion is None


def test_scheduled_deload_can_be_applied_after_confirmation():
    with store_with() as store:
        conn = store.connection
        repositories.append_athlete_profile(
            conn, effective_from="2024-01-01",
            block_start_date="2024-01-01",
        )
        suggestion = deload_feature.scheduled_decision(conn, "2024-02-05")
        entry = programme.build_programme(
            conn, start="2024-02-05", weeks=1, per_week=1,
            start_session_type="squat",
        )[0]
        applied = deload_mod.apply(entry.prescription, suggestion)
    assert suggestion is not None
    assert applied.fallback_level == "fatigue_reduced"
    assert applied.notes["deload"]["trigger"] == "scheduled"
    assert applied.notes["deload_suggestion"]["applied"] is False
    assert any("MOD-DELOAD-001" in warning for warning in applied.warnings)
    squat = next(item for item in applied.items if item.exercise_id == "ssb_squat")
    assert squat.sets == 2


def test_legacy_postponement_records_keep_the_historical_schedule_anchor():
    with store_with() as store:
        conn = store.connection
        repositories.append_athlete_profile(
            conn, effective_from="2024-01-01",
            block_start_date="2024-01-01",
        )
        conn.execute(
            "INSERT INTO scheduled_deload_postponement "
            "(operation_id, recorded_on, postponed_until) VALUES (?, ?, ?)",
            ("legacy-operation", "2024-02-05", "2024-04-01"),
        )
        old_due_week = deload_feature.scheduled_reason(conn, "2024-03-18")
        window_start = deload_feature.scheduled_reason(conn, "2024-04-01")
        window_end = deload_feature.scheduled_reason(conn, "2024-04-07")
        after_window = deload_feature.scheduled_reason(conn, "2024-04-08")
        shifted_next = deload_feature.scheduled_reason(conn, "2024-05-13")

    assert old_due_week is None
    assert window_start is not None
    assert "postponed window starting 2024-04-01" in window_start
    assert window_end is not None
    assert after_window is None
    assert shifted_next is not None


def test_declared_break_supersedes_a_postponed_schedule():
    with store_with() as store:
        conn = store.connection
        repositories.append_athlete_profile(
            conn, effective_from="2024-01-01",
            block_start_date="2024-01-01",
        )
        conn.execute(
            "INSERT INTO scheduled_deload_postponement "
            "(operation_id, recorded_on, postponed_until) VALUES (?, ?, ?)",
            ("legacy-break", "2024-02-05", "2024-03-01"),
        )
        breaks_feature.record(
            conn,
            starts_on="2024-02-12",
            ends_on="2024-02-16",
            reason="holiday",
        )
        during_break = deload_feature.scheduled_reason(conn, "2024-02-13")
        after_break = deload_feature.scheduled_reason(conn, "2024-03-01")
        reset_window = deload_feature.scheduled_reason(conn, "2024-03-23")

    assert during_break is None
    assert after_break is None
    assert reset_window is not None


def test_scheduled_deload_decisions_are_persistent_and_event_scoped():
    with store_with() as store:
        conn = store.connection
        repositories.append_athlete_profile(
            conn, effective_from="2024-01-01",
            block_start_date="2024-01-01",
        )
        due = deload_feature.scheduled_decision(conn, "2024-02-05")
        assert due is not None
        assert due.event_id == "scheduled:2024-01-01:2024-02-05"
        deferred_id = deload_feature.record_scheduled_decision(
            conn,
            event=due,
            decision="defer",
            expected_decision_id=None,
            operation_id="defer-once",
            issuance_id="issuance-1",
            decided_at="2024-02-05T12:00:00Z",
        )
        duplicate_id = deload_feature.record_scheduled_decision(
            conn,
            event=due,
            decision="defer",
            expected_decision_id=None,
            operation_id="defer-once",
            issuance_id="issuance-1",
            decided_at="2024-02-05T12:00:00Z",
        )
        reconsidered = deload_feature.scheduled_decision(
            conn, "2024-02-12", include_deferred=True
        )
        assert reconsidered is not None
        assert reconsidered.event_id == due.event_id
        assert reconsidered.owner_decision == "deferred"
        assert reconsidered.owner_decision_id == deferred_id
        # A deferral is never an actionable suggestion: the header stays quiet and the next
        # prescription issuance is what presents the choice again (see the rule test below).
        for day in ("2024-02-05", "2024-02-06"):
            header = programme.header(conn, day)["deload"]
            assert header["status"] == "none"
            assert header["decision"] == "deferred"
        # The deferred event is still the newest block, so it is re-presented after its window.
        after_window = deload_feature.scheduled_decision(
            conn, "2024-03-01", include_deferred=True
        )
        assert after_window is not None
        assert after_window.event_id == due.event_id
        next_block_due = deload_feature.scheduled_decision(
            conn, "2024-03-18", include_deferred=True
        )
        assert next_block_due is not None
        assert next_block_due.event_id == "scheduled:2024-01-01:2024-03-18"
        assert next_block_due.owner_decision is None

        accepted_id = deload_feature.record_scheduled_decision(
            conn,
            event=reconsidered,
            decision="accept",
            expected_decision_id=deferred_id,
            operation_id="accept-next",
            issuance_id="issuance-2",
            decided_at="2024-02-12T12:00:00Z",
        )
        later_block = deload_feature.scheduled_decision(conn, "2024-03-18")
        assert later_block is not None
        assert later_block.event_id != due.event_id
        dismissed_id = deload_feature.record_scheduled_decision(
            conn,
            event=later_block,
            decision="dismiss",
            expected_decision_id=None,
            operation_id="dismiss-next-block",
            issuance_id="issuance-3",
            decided_at="2024-03-18T12:00:00Z",
        )
        assert programme.header(conn, "2024-03-18")["deload"]["status"] == "none"
        assert duplicate_id == deferred_id
        assert accepted_id > deferred_id
        assert dismissed_id > accepted_id
        assert conn.execute(
            "SELECT COUNT(*) FROM scheduled_deload_decision"
        ).fetchone()[0] == 3


def test_deferral_eligibility_is_decided_by_issuance_not_by_the_calendar():
    """One rule for issuance, header and nudge: the deferring issuance is not asked again."""
    deferred = deload_feature.DeloadDecision(
        reason="scheduled deload", trigger="scheduled",
        owner_decision="deferred", owner_reconsider_after="issuance-1",
    )
    # The issuance that recorded the deferral already answered it.
    assert deload_feature.deferral_reconsiderable(
        deferred, issuance_id="issuance-1"
    ) is False
    # Any later issuance is the next eligible issuance.
    assert deload_feature.deferral_reconsiderable(
        deferred, issuance_id="issuance-2"
    ) is True
    # The header and the nudge have no issuance, so the deferral is still in force for them.
    assert deload_feature.deferral_reconsiderable(deferred) is False
    for owner_decision in (None, "accepted", "dismissed"):
        other = deload_feature.DeloadDecision(
            reason="scheduled deload", trigger="scheduled",
            owner_decision=owner_decision,
        )
        assert deload_feature.deferral_reconsiderable(
            other, issuance_id="issuance-2"
        ) is False
    assert deload_feature.deferral_reconsiderable(None, issuance_id="x") is False


def test_a_new_block_retires_an_unresolved_deferral_from_an_older_block():
    with store_with() as store:
        conn = store.connection
        repositories.append_athlete_profile(
            conn, effective_from="2024-01-01",
            block_start_date="2024-01-01",
        )
        first = deload_feature.scheduled_decision(conn, "2024-02-05")
        assert first is not None
        deload_feature.record_scheduled_decision(
            conn,
            event=first,
            decision="defer",
            expected_decision_id=None,
            operation_id="defer-first-block",
            issuance_id="issuance-1",
            decided_at="2024-02-05T12:00:00Z",
        )

        # The next block comes due and is dismissed; the older deferral must not survive it.
        second = deload_feature.scheduled_decision(conn, "2024-03-18")
        assert second is not None
        assert second.event_id == "scheduled:2024-01-01:2024-03-18"
        deload_feature.record_scheduled_decision(
            conn,
            event=second,
            decision="dismiss",
            expected_decision_id=None,
            operation_id="dismiss-second-block",
            issuance_id="issuance-2",
            decided_at="2024-03-18T12:00:00Z",
        )

        after_second_window = deload_feature.scheduled_decision(
            conn, "2024-04-10", include_deferred=True
        )
        next_block = deload_feature.scheduled_decision(
            conn, "2024-04-29", include_deferred=True
        )
        # Between blocks nothing is presented: the first block is retired, not re-offered.
        assert after_second_window is None
        assert next_block is not None
        assert next_block.event_id == "scheduled:2024-01-01:2024-04-29"
        assert next_block.owner_decision is None

        # The historical decision is preserved even though its block can no longer be presented.
        assert conn.execute(
            "SELECT COUNT(*) FROM scheduled_deload_decision WHERE event_id = ?",
            (first.event_id,),
        ).fetchone()[0] == 1


def test_a_deferral_is_retired_once_its_block_is_skipped_entirely():
    """A later block that was never answered still supersedes the older deferral."""
    with store_with() as store:
        conn = store.connection
        repositories.append_athlete_profile(
            conn, effective_from="2024-01-01",
            block_start_date="2024-01-01",
        )
        first = deload_feature.scheduled_decision(conn, "2024-02-05")
        assert first is not None
        deload_feature.record_scheduled_decision(
            conn,
            event=first,
            decision="defer",
            expected_decision_id=None,
            operation_id="defer-skipped-block",
            issuance_id="issuance-1",
            decided_at="2024-02-05T12:00:00Z",
        )
        # No prescription was ever requested during the second block's window.
        after_skipped_block = deload_feature.scheduled_decision(
            conn, "2024-04-10", include_deferred=True
        )
        assert after_skipped_block is None


def test_four_and_five_day_programmes_use_spaced_weekdays():
    four = programme._dates(dt.date(2024, 1, 1), 1, 4)
    five = programme._dates(dt.date(2024, 1, 1), 1, 5)
    assert [day.weekday() for day in four] == [0, 2, 4, 6]
    assert [day.weekday() for day in five] == [0, 1, 3, 4, 6]
    assert len(four) == 4 and len(five) == 5

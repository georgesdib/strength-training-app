"""Periodic review reminders are prompts; only human acknowledgements are written."""

from __future__ import annotations

import datetime as dt

from strength_coach.features import reviews
from strength_coach.store import db, repositories


def test_readiness_review_is_due_then_completed_and_snoozed():
    store = db.Store(":memory:")
    try:
        conn = store.connection
        initial = reviews.status(conn, "2024-01-01")
        readiness = next(t for t in initial["tasks"] if t["key"] == "readiness_thresholds")
        assert readiness["status"] == "due"
        assert readiness["periodic"] is True

        repositories.append_maintenance_review(
            conn, task_key="readiness_thresholds", action="completed",
            reviewed_on="2024-01-01", decision="kept", note="no change",
        )
        after = next(
            t for t in reviews.status(conn, "2024-01-02")["tasks"]
            if t["key"] == "readiness_thresholds"
        )
        assert after["status"] == "not_due"
        assert after["due_on"] == (dt.date(2024, 1, 1) + dt.timedelta(weeks=12)).isoformat()

        repositories.append_maintenance_review(
            conn, task_key="readiness_thresholds", action="snoozed",
            reviewed_on="2024-01-02", snoozed_until="2024-01-16",
        )
        snoozed = next(
            t for t in reviews.status(conn, "2024-01-10")["tasks"]
            if t["key"] == "readiness_thresholds"
        )
        assert snoozed["status"] == "snoozed"
    finally:
        store.close()


def test_enabling_the_volume_budget_adds_no_standing_review_reminder():
    # The "Volume review (standing)" card was removed from Today on 2026-11-22: it had no clock
    # and no acknowledgement, so it read as a permanent warning. The budget is inspected in the
    # Prescribe volume panels, and enabling it must not resurrect the reminder.
    store = db.Store(":memory:")
    try:
        conn = store.connection
        before = [t["key"] for t in reviews.status(conn, "2026-10-26")["tasks"]]
        repositories.append_athlete_profile(
            conn, effective_from="2026-10-26",
            volume_budget_enabled=True,
        )
        after = [t["key"] for t in reviews.status(conn, "2026-10-26")["tasks"]]
    finally:
        store.close()
    assert "volume_review" not in before
    assert after == before


def test_review_status_reports_data_gaps_without_writing():
    store = db.Store(":memory:")
    try:
        report = reviews.status(store.connection, "2024-01-01")
    finally:
        store.close()
    tasks = {task["key"]: task for task in report["tasks"]}
    # The rubric calibration prompt is retired (DEC-EVAL-08); its absence is the contract.
    assert "rubric_labels" not in tasks
    # The HR recovery probe was retired to Legacy (DEC-HR-01); no Today card remains.
    assert "hr_recovery_probe" not in tasks
    assert tasks["srpe_coverage"]["status"] == "attention"
    assert tasks["back_pattern"]["status"] == "ok"


def test_back_pattern_review_only_fires_on_an_actual_flare():
    store = db.Store(":memory:")
    try:
        conn = store.connection
        repositories.append_symptom(
            conn, logged_on="2024-01-10", timing="pre_session", region="low_back", level=0,
        )
        task = next(
            item for item in reviews.status(conn, "2024-01-10")["tasks"]
            if item["key"] == "back_pattern"
        )
        assert task["status"] == "ok"
        assert task["doc"] == "docs/technical/readiness/SYMPTOM-LOGGING.md"

        repositories.append_symptom(
            conn, logged_on="2024-01-11", timing="pre_session", region="low_back", level=2,
        )
        task = next(
            item for item in reviews.status(conn, "2024-01-11")["tasks"]
            if item["key"] == "back_pattern"
        )
        assert task["status"] == "attention"
        assert "flare" in task["summary"].lower()
    finally:
        store.close()


def test_substitution_review_is_a_periodic_task():
    store = db.Store(":memory:")
    try:
        conn = store.connection
        report = reviews.status(conn, "2024-01-01")
        task = next(t for t in report["tasks"] if t["key"] == "exercise_substitution")
        assert task["status"] == "due"
        assert task["periodic"] is True
        repositories.append_maintenance_review(
            conn, task_key="exercise_substitution", action="completed",
            reviewed_on="2024-01-01", decision="kept", note="suggestions still useful",
        )
        after = next(
            t for t in reviews.status(conn, "2024-01-02")["tasks"]
            if t["key"] == "exercise_substitution"
        )
        assert after["status"] == "not_due"
    finally:
        store.close()

def test_the_fatigue_signal_review_is_periodic_and_points_at_the_adr():
    store = db.Store(":memory:")
    try:
        conn = store.connection
        task = next(
            t for t in reviews.status(conn, "2024-01-01")["tasks"]
            if t["key"] == "fatigue_signals"
        )
        assert task["periodic"] is True
        assert task["status"] == "due"
        assert task["doc"] == "docs/technical/features/FATIGUE-SIGNALS.md"
        assert any("Shadow review" in step for step in task["steps"])
        repositories.append_maintenance_review(
            conn, task_key="fatigue_signals", action="completed",
            reviewed_on="2024-01-01", decision="kept", note="no change",
        )
        after = next(
            t for t in reviews.status(conn, "2024-01-02")["tasks"]
            if t["key"] == "fatigue_signals"
        )
        assert after["status"] == "not_due"
        assert after["due_on"] == (dt.date(2024, 1, 1) + dt.timedelta(weeks=8)).isoformat()
        assert reviews.snooze_days("fatigue_signals") == 14
    finally:
        store.close()


def test_afc_followups_are_tracked_and_afc5a_waits_for_its_gate():
    from strength_coach.store import repositories

    store = db.Store(":memory:")
    try:
        conn = store.connection
        tasks = {task["key"]: task for task in reviews.status(conn, "2026-11-13")["tasks"]}
        assert tasks["afc_device_acceptance"]["status"] == "attention"
        assert tasks["afc_device_acceptance"]["periodic"] is True
        assert tasks["afc_5a_historical"]["status"] == "waiting"
        assert tasks["afc_5a_historical"]["due_on"] is None
        assert tasks["afc_5a_historical"]["periodic"] is False
        gate = tasks["afc_5a_historical"]["details"]["gate"]
        assert gate["met"] is False
        assert gate["eligible_sessions"] == 0
        assert gate["required_sessions"] == 20
        assert gate["best_lift"] is None

        repositories.append_maintenance_review(
            conn, task_key="afc_device_acceptance", action="completed",
            reviewed_on="2026-11-13", decision="not_applicable",
        )
        done = {
            task["key"]: task for task in reviews.status(conn, "2026-11-14")["tasks"]
        }
        assert done["afc_device_acceptance"]["status"] == "done"
    finally:
        store.close()



def test_every_review_renders_its_steps_as_text():
    # A step is a sentence, not a mapping: an unquoted colon in the YAML turns the line into
    # {key: value} and the card then prints "[object Object]" instead of the instruction.
    store = db.Store(":memory:")
    try:
        tasks = reviews.status(store.connection, "2024-01-01")["tasks"]
    finally:
        store.close()
    for task in tasks:
        for field in ("steps", "dont"):
            for entry in task[field]:
                assert isinstance(entry, str), (task["key"], field, entry)

def test_a_flaring_region_gets_its_own_review_task():
    store = db.Store(":memory:")
    try:
        conn = store.connection
        repositories.append_symptom(
            conn, logged_on="2024-01-10", timing="pre_session", region="shoulder", level=3,
        )
        task = next(
            t for t in reviews.status(conn, "2024-01-11")["tasks"]
            if t["key"] == "injury_shoulder"
        )
        assert task["status"] == "attention"
        assert task["label"] == "Shoulder flare review"
        assert task["details"]["region"] == "shoulder"
        assert task["details"]["linked_exercises"]

        repositories.append_symptom(
            conn, logged_on="2024-01-12", timing="pre_session", region="shoulder", level=0,
        )
        keys = {t["key"] for t in reviews.status(conn, "2024-01-13")["tasks"]}
        assert "injury_shoulder" not in keys
        # The back keeps its own task whether or not a region is flaring.
        assert "back_pattern" in keys
    finally:
        store.close()

"""The advisory guard derived from qualifying primary-compound working sets."""

from __future__ import annotations

from dataclasses import replace

import pandas as pd
import pytest

from strength_coach.features import recovery_guard

ENTITIES = {
    "squat": {"primary_compound": True, "pattern": "squat"},
    "bench": {"primary_compound": True, "pattern": "horizontal_push"},
    "curl": {"primary_compound": False, "pattern": "elbow_flexion"},
}
CONFIG = recovery_guard.RecoveryGuardConfig.load()


def row(date: str, *, exercise: str = "squat", reps: int = 3, rir: int = 0,
        working: bool = True, set_id: int = 1) -> dict:
    return {
        "date": pd.Timestamp(date),
        "exercise_id": exercise,
        "session_id": f"s{date}",
        "set_id": set_id,
        "is_working_set": working,
        "rir": rir,
        "reps": reps,
        "load_kg": 100.0,
        "e1rm_kg": 100.0 * (1.0 + (reps + rir) / 30.0),
    }


def status(rows: list[dict], on_date: str, *, active_back: bool = False):
    return recovery_guard.status_from_sets(
        pd.DataFrame(rows),
        on_date,
        entities=ENTITIES,
        config=CONFIG,
        active_back=active_back,
    )


def test_the_qualifying_range_is_read_from_config() -> None:
    config = replace(CONFIG, qualifying=replace(CONFIG.qualifying, rir=1))
    report = recovery_guard.status_from_sets(
        pd.DataFrame([row("2024-01-01", rir=1)]), "2024-01-01",
        entities=ENTITIES, config=config,
    )
    assert report.status == "recent"


def test_guard_config_requires_every_policy_field() -> None:
    with pytest.raises(ValueError, match="missing"):
        recovery_guard.RecoveryGuardConfig.from_document({})


def test_guard_config_patterns_must_exist_in_the_taxonomy() -> None:
    from strength_coach.utils import exercises

    config = recovery_guard.RecoveryGuardConfig.load()
    config.validate_against(exercises.taxonomy().entities)


def test_rir_zero_on_a_primary_compound_is_recent_for_the_set_day() -> None:
    report = status([row("2024-01-01")], "2024-01-01")
    assert report.status == "recent"
    assert report.guard_until == "2024-01-02"
    assert report.sets[0]["region"] == "axial"


def test_the_window_expires_and_the_status_clears() -> None:
    assert status([row("2024-01-01")], "2024-01-02").status == "clear"


def test_an_accessory_or_rir_one_does_not_trigger() -> None:
    assert status([row("2024-01-01", exercise="curl")], "2024-01-01").status == "clear"
    assert status([row("2024-01-01", rir=1)], "2024-01-01").status == "clear"
    assert status([row("2024-01-01", working=False)], "2024-01-01").status == "clear"


def test_reps_above_five_do_not_trigger_the_guard() -> None:
    assert status([row("2024-01-01", reps=6)], "2024-01-01").status == "clear"


def test_a_one_rep_exposure_gets_the_longer_axial_window() -> None:
    report = status([row("2024-01-01", reps=1)], "2024-01-02")
    assert report.status == "recent"
    assert report.guard_until == "2024-01-03"


def test_an_upper_body_exposure_keeps_the_upper_window() -> None:
    report = status([row("2024-01-01", exercise="bench")], "2024-01-01")
    assert report.status == "recent"
    assert report.guard_until == "2024-01-02"
    assert report.sets[0]["region"] == "upper"


def test_an_active_back_symptom_extends_lower_axial_to_72_hours() -> None:
    report = status([row("2024-01-01", reps=3)], "2024-01-03", active_back=True)
    assert report.status == "recent"
    assert report.guard_until == "2024-01-04"


def test_a_qualifying_row_needs_an_e1rm_estimate() -> None:
    item = row("2024-01-01")
    item["e1rm_kg"] = None
    assert status([item], "2024-01-01").status == "clear"


def test_the_lookback_limits_the_listed_sets() -> None:
    report = status([row("2023-12-01")], "2024-01-01")
    assert report.status == "clear"
    assert report.sets == ()


def test_the_lookback_includes_exactly_the_configured_days() -> None:
    included = status([row("2024-01-01")], "2024-01-07")
    excluded = status([row("2024-01-01")], "2024-01-08")
    assert included.status == "clear"
    assert len(included.sets) == 1
    assert excluded.sets == ()


@pytest.mark.parametrize(("level", "on", "expected"), [
    (1, "2024-01-01", True),
    (0, "2024-01-01", False),
    (1, "2023-12-20", True),
    (1, "2023-12-19", False),
    (2, "2023-12-01", False),
    (None, "2024-01-01", False),
])
def test_back_symptom_window(level, on, expected) -> None:
    assert recovery_guard.active_back_symptom(
        level, on, "2024-01-02", CONFIG,
    ) is expected


def test_status_reads_rir_zero_from_stored_clean_sets() -> None:
    from conftest import make_training

    from strength_coach.store import db, importer

    training = make_training([{
        "Date": "2024-01-01",
        "Exercise": "Safety Squat Bar",
        "Weight_Used": "100",
        "Reps_Done": "3",
        "RIR": "0",
    }])
    store = db.Store(":memory:")
    try:
        importer.import_export(
            store.connection,
            training,
            training_sha256=importer.sha256_frame(training),
        )
        report = recovery_guard.status(store.connection, "2024-01-01")
    finally:
        store.close()
    assert report.status == "recent"
    assert report.sets[0]["exercise_id"] == "ssb_squat"


def test_the_prescription_carries_the_derived_guard_warning() -> None:
    from test_prescribe import BASE_HISTORY, store_with

    from strength_coach.prescribe import build_prescription

    rows = list(BASE_HISTORY) + [{
        "Date": "2024-01-01", "Exercise": "Trap Bar Deadlift", "Weight_Used": "180",
        "RIR": "0", "Reps_Done": "1",
    }]
    with store_with(rows) as store:
        prescription = build_prescription(
            store.connection, for_date="2024-01-02", session_type="hinge",
        )
    guard = prescription.notes["recovery_guard"]
    assert guard["status"] == "recent"
    assert guard["guard_until"] == "2024-01-03"
    assert any("recovery guard:" in warning for warning in prescription.warnings)


def _save_guard_override(conn, windows_days: dict[str, int]) -> None:
    from strength_coach import settings_profile

    settings_profile.save(
        conn,
        set_values={"recovery_guard.override": {"windows_days": windows_days}},
        effective_from="2024-01-01",
        guard_confirmed=True,
        reason="guard review",
    )


def test_the_prescription_guard_window_honours_the_profile_override() -> None:
    """Issue #66: resolved.guard must reach the engine, not just the profile resolver.

    The config document gives a lower/axial 1RM exposure 2 days (guard to 2024-01-03);
    a profile override lengthening that window to 4 days must move the prescription's
    guard note and warning to 2024-01-05.
    """
    from test_prescribe import BASE_HISTORY, store_with

    from strength_coach.prescribe import build_prescription

    rows = list(BASE_HISTORY) + [{
        "Date": "2024-01-01", "Exercise": "Trap Bar Deadlift", "Weight_Used": "180",
        "RIR": "0", "Reps_Done": "1",
    }]
    with store_with(rows) as store:
        _save_guard_override(store.connection, {"lower_1rm": 4})
        prescription = build_prescription(
            store.connection, for_date="2024-01-02", session_type="hinge",
        )
    guard = prescription.notes["recovery_guard"]
    assert guard["status"] == "recent"
    assert guard["guard_until"] == "2024-01-05"
    assert any(
        "recovery guard:" in warning and "2024-01-05" in warning
        for warning in prescription.warnings
    )


def _seed_overridden_guard_db(path) -> None:
    """A file DB whose only guard exposure is clear under the document windows.

    The 2024-01-01 axial 3-rep RIR-0 set gets the document's one-day lower_2rm_5rm
    window (guard to 2024-01-02), so on 2024-01-03 it is clear unless
    the profile override lengthening that window to 4 days (guard to 2024-01-05) is honoured.
    """
    from conftest import make_training

    from strength_coach.store import db, importer

    training = make_training([{
        "Date": "2024-01-01",
        "Exercise": "Safety Squat Bar",
        "Weight_Used": "100",
        "Reps_Done": "3",
        "RIR": "0",
    }])
    store = db.Store(path)
    try:
        importer.import_export(
            store.connection,
            training,
            training_sha256=importer.sha256_frame(training),
        )
        _save_guard_override(store.connection, {"lower_2rm_5rm": 4})
    finally:
        store.close()


def test_cli_guard_status_honours_the_profile_override(tmp_path, capsys) -> None:
    from strength_coach import cli

    path = tmp_path / "coach.db"
    _seed_overridden_guard_db(path)
    assert cli.main([
        "--db", str(path), "exposure", "status", "--date", "2024-01-03",
    ]) == 0
    out = capsys.readouterr().out
    assert "status: recent" in out
    assert "window to 2024-01-05" in out


def test_web_guard_status_honours_the_profile_override(tmp_path) -> None:
    import json
    import threading
    import urllib.request

    from strength_coach.web.server import create_server

    path = tmp_path / "coach.db"
    _seed_overridden_guard_db(path)
    httpd = create_server(path, "127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        url = (
            f"http://127.0.0.1:{httpd.server_address[1]}"
            "/api/recovery-guard?date=2024-01-03"
        )
        with urllib.request.urlopen(url) as response:
            assert response.status == 200
            payload = json.loads(response.read().decode())
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
    assert payload["status"] == "recent"
    assert payload["guard_until"] == "2024-01-05"

"""Schema v22 volume/exposure/spinal history (issue #98 PR 4, #123).

The exporter states raw rows/policy only; the checker restates the
core derivation independently. These tests pin the raw block shape
and bounds, parity against the flag-off Python derivations on a
synthetic store, profile-override reach, and tamper rejection.
All data is invented.
"""

from __future__ import annotations

import copy

import pytest

from strength_coach import settings_profile
from strength_coach.features import volume as volume_feature
from strength_coach.prescribe import rust_export, rust_validity, volume_budget
from strength_coach.prescribe.store_view import StoreView
from strength_coach.store import db, repositories

FOR_DATE = "2026-11-04"  # Wednesday; Monday is 2026-11-02.


def _insert_sets(
    store: db.Store,
    *,
    session_id: str,
    date: str,
    exercise_id: str,
    sets: int,
    load_kg: float = 20.0,
    rir: float | None = 2.0,
) -> None:
    conn = store.connection
    conn.execute(
        "INSERT INTO session (session_id, occurred_on, workout_label, set_count, "
        "working_set_count, exercise_count, main_lifts, session_type, source) "
        "VALUES (?, ?, 'synthetic', ?, ?, 1, '[]', 'squat', 'workout')",
        (session_id, date, sets, sets),
    )
    for index in range(sets):
        conn.execute(
            "INSERT INTO raw_row (table_name, source_row, file_sha256, payload) "
            "VALUES ('training', ?, ?, '{}')",
            (abs(hash((session_id, index))) % 10**9, f"synthetic-{session_id}-{index}"),
        )
        raw_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO clean_set (raw_id, session_id, occurred_on, exercise_id, "
            "raw_exercise, load_kg, load_basis, reps, reps_unit, rir, rir_source, "
            "velocity_present, is_working_set, flags) VALUES "
            "(?, ?, ?, ?, ?, ?, 'external', 8, 'reps', ?, 'logged', 0, 1, '[]')",
            (raw_id, session_id, date, exercise_id, exercise_id, load_kg, rir),
        )
    conn.commit()


def _store() -> db.Store:
    store = db.Store(":memory:")
    repositories.append_athlete_profile(
        store.connection, effective_from="2026-01-01", max_session_minutes=90
    )
    # Three prior Mondays: rows under MEV, squats within.
    for index, date in enumerate(("2026-10-12", "2026-10-19", "2026-10-26")):
        _insert_sets(
            store, session_id=f"row-{index}", date=date,
            exercise_id="dumbbell_row", sets=2,
        )
        _insert_sets(
            store, session_id=f"squat-{index}", date=date,
            exercise_id="ssb_squat", sets=7, load_kg=100.0,
        )
    # Current week (Monday): done sets + a spinal exposure.
    _insert_sets(
        store, session_id="monday-squat", date="2026-11-02",
        exercise_id="competition_squat", sets=3, load_kg=120.0,
    )
    _insert_sets(
        store, session_id="monday-row", date="2026-11-02",
        exercise_id="dumbbell_row", sets=4,
    )
    return store


def _document(store: db.Store) -> dict:
    return rust_export.build_document(
        store.connection, for_date=FOR_DATE, session_type="squat", seed=42
    )


def test_narrow_volume_document_projects_the_full_document_facts() -> None:
    store = _store()
    try:
        full = _document(store)
        narrow = rust_export.build_read_only_volume_document(
            store.connection, for_date=FOR_DATE
        )
    finally:
        store.close()

    assert narrow["schema_version"] == full["schema_version"]
    assert narrow["date"] == FOR_DATE
    assert narrow["breaks"] == full["volume"]["breaks"]
    assert narrow["deload_applied_dates"] == full["volume"]["deload_applied_dates"]
    assert narrow["exemptions"] == full["volume"]["exemptions"]
    assert narrow["policy"] == {
        key: full["volume"]["policy"][key]
        for key in ("volume", "budget", "exposure")
    }
    assert narrow["tolerance"] == full["constraints"]["volume"]["tolerance"]
    assert narrow["under_mev_enabled"] == full["under_mev"]["enabled"]

    projection = full["volume"]["exercise_projection"]
    assert set(narrow["exercise_projection"]) == set(projection)
    for exercise_id, row in projection.items():
        assert narrow["exercise_projection"][exercise_id] == {
            key: row[key]
            for key in (
                "pattern", "volume_target_key", "primary_muscles", "taxonomy_flags"
            )
        }
    expected_sets = [
        {
            "set_id": row["set_id"],
            "session_id": row["session_id"],
            "exercise_id": row["exercise_id"],
            "date": row["date"],
            "rir": row["rir"],
            "is_working_set": row["is_working_set"],
        }
        for row in full["history"]["continuity_sets"]
        if row["is_working_set"]
    ]
    assert narrow["continuity_sets"] == expected_sets

    narrow_regions = narrow["injury"]["injury_regions"]
    full_regions = full["safety"]["injury_regions"]
    assert [row["region"] for row in narrow_regions] == [
        row["region"] for row in full_regions
    ]
    for narrow_row, full_row in zip(narrow_regions, full_regions, strict=True):
        assert narrow_row == {
            "region": full_row["region"],
            "signal_enabled": full_row["signal_enabled"],
            "max_entry_age_days": full_row["max_entry_age_days"],
            "direct": full_row["direct"],
        }


def test_raw_volume_block_shape_and_no_derived_fields() -> None:
    store = _store()
    try:
        document = _document(store)
    finally:
        store.close()
    assert document["schema_version"] == 27
    volume = document["volume"]
    assert set(volume) == {
        "breaks", "deload_applied_dates", "exemptions",
        "exercise_projection", "policy",
    }
    policy = volume["policy"]
    assert set(policy) == {"volume", "budget", "exposure", "spinal"}
    assert "keys" not in policy["volume"]
    assert "managed_keys" not in policy["volume"]
    keys = [row["group"] for row in policy["budget"]["weekly_target"]]
    landmark_groups = {row["group"] for row in policy["volume"]["landmarks"]}
    managed = [key for key in keys if key in landmark_groups]
    assert set(managed) == landmark_groups
    assert document["constraints"]["volume"]["groups"] == [
        {"group": key} for key in managed
    ]
    # Derived fields are not on the wire anywhere.
    assert "spent" not in document["constraints"]["spinal"]
    assert "band_low_total_sets" not in document["constraints"]["volume"]
    assert "groups" not in document["under_mev"]
    for field in ("signal", "ratio", "abstain", "groups"):
        assert field not in document["trims"]["exposure"]
    for group in document["trims"]["mrv"]["groups"]:
        assert set(group) == {"group", "mrv"}
    for field in ("week", "prior_cost", "prior_mix"):
        assert field not in document["trims"]["spinal"]
    # MRV groups state the landmark policy order.
    assert [g["group"] for g in document["trims"]["mrv"]["groups"]] == [
        row["group"] for row in policy["volume"]["landmarks"]
    ]
    # Projection covers the taxonomy; candidate exercises included.
    projection = volume["exercise_projection"]
    assert projection["ssb_squat"]["pattern"] == "squat"
    assert projection["ssb_squat"]["volume_target_key"] == "squat"
    assert len(projection) > 50


def test_derivation_parity_with_flag_off_python() -> None:
    store = _store()
    try:
        document = _document(store)
        view = StoreView.from_connection(store.connection, FOR_DATE)
        panel = volume_budget.week_panel_from_store(
            view, FOR_DATE, [], session_type="squat"
        )
        cfg = view.features.volume
        from dataclasses import replace

        report = volume_feature.compute(
            view.clean_sets(),
            on_date=FOR_DATE,
            config=replace(cfg, window_weeks=cfg.under_mev_weeks),
            reset_weeks=volume_feature.reset_weeks(
                view.declared_breaks(), FOR_DATE, cfg.under_mev_weeks
            ),
            entities=view.taxonomy.entities,
        )
        exposure = view.exposure_report()
    finally:
        store.close()
    prepared = rust_validity.prepare_document(document)

    # Weekly ledger: done/target per managed group, band from panel.
    groups = {row["group"]: row for row in prepared["constraints"]["volume"]["groups"]}
    for key, panel_group in panel["groups"].items():
        assert groups[key]["done_sets"] == panel_group["completed"], key
        assert groups[key]["target_sets"] == panel_group["target"], key
    assert prepared["constraints"]["volume"]["band_low_total_sets"] == pytest.approx(
        panel["band"]["low"], abs=0.05
    )
    assert prepared["constraints"]["volume"]["band_high_total_sets"] == pytest.approx(
        panel["band"]["high"], abs=0.05
    )

    # Under-MEV groups match the flag-off landmark report.
    oracle = {}
    for row in report["patterns"]:
        oracle.setdefault(row["group"], row)
    derived = {row["group"]: row for row in prepared["under_mev"]["groups"]}
    assert set(derived) == set(oracle)
    for group, row in derived.items():
        assert row["status"] == oracle[group]["status"], group
        assert row["average_sets"] == pytest.approx(
            oracle[group]["group_average"], abs=0.005
        ), group
    assert derived["horizontal_pull"]["status"] == "under"

    # Exposure signal/ratio/abstain/groups match the flag-off report.
    trim = prepared["trims"]["exposure"]
    assert trim["signal"] == exposure.signal
    assert trim["abstain"] == list(exposure.abstain)
    if exposure.ratio is None:
        assert trim["ratio"] is None
    else:
        assert trim["ratio"] == pytest.approx(exposure.ratio)
    oracle_groups = {row.group: row for row in exposure.groups}
    assert {row["group"] for row in trim["groups"]} == set(oracle_groups)
    for row in trim["groups"]:
        want = oracle_groups[row["group"]]
        assert row["acute_hard_sets"] == want.acute_hard_sets
        assert row["chronic_hard_sets"] == want.chronic_hard_sets
        assert row["signal"] == want.signal

    # MRV prior sets: trailing-week counts (Mon row 4 + prior Mon
    # row 2 is outside the strict window; squat 3).
    prior = {row["group"]: row["prior_sets"] for row in prepared["trims"]["mrv"]["groups"]}
    assert prior["horizontal_pull"] == 4
    assert prior["squat"] == 3

    # Spinal spent and prior cost are one derivation; week labelled.
    assert prepared["constraints"]["spinal"]["spent"] == pytest.approx(
        prepared["trims"]["spinal"]["prior_cost"]
    )
    assert prepared["constraints"]["spinal"]["spent"] > 0
    assert prepared["trims"]["spinal"]["week"] == "2026-W45"
    assert prepared["trims"]["spinal"]["prior_mix"] == [
        {"exercise_id": "competition_squat", "exposures": 1}
    ]


def test_breaks_deload_exemptions_bounded_with_cancellation_closure() -> None:
    store = _store()
    try:
        conn = store.connection
        old_break = repositories.append_declared_break(
            conn, starts_on="2026-01-05", ends_on="2026-01-11", reason="holiday"
        )
        window_break = repositories.append_declared_break(
            conn, starts_on="2026-10-19", ends_on="2026-10-25", reason="illness"
        )
        repositories.append_declared_break(
            conn, starts_on="2026-10-20", ends_on="2026-10-20",
            reason="cancelled", cancels_break_id=window_break,
        )
        run = repositories.start_run(conn, input_hash="t", code_version="t")
        repositories.append_prescription(
            conn, prescription_id="p1", run_id=run.run_id, for_date="2026-10-20",
            session_type="squat", fallback_level="full",
            rule_document_version="t", calibration_ids=(),
            approved_by="deterministic", items=[],
        )
        repositories.append_prescription_modifier(
            conn, prescription_id="p1", modifier_key="MOD-DELOAD-001",
            applied_on="2026-10-20", detail={},
        )
        repositories.append_volume_exemption(
            conn, prescription_id="p1", effective_on="2026-11-03",
            pattern="squat", sets=2, source="MOD-FAT-001",
        )
        repositories.append_volume_exemption(
            conn, prescription_id="p1", effective_on="2026-10-27",
            pattern="squat", sets=5, source="MOD-FAT-001",
        )
        conn.commit()
        document = _document(store)
    finally:
        store.close()
    breaks = document["volume"]["breaks"]
    break_ids = {row["break_id"] for row in breaks}
    assert window_break in break_ids
    assert old_break not in break_ids  # outside the union window
    assert any(row["cancels_break_id"] == window_break for row in breaks)
    assert document["volume"]["deload_applied_dates"] == ["2026-10-20"]
    # Only the current-week exemption travels.
    assert document["volume"]["exemptions"] == [
        {"effective_on": "2026-11-03", "pattern": "squat", "sets": 2}
    ]
    prepared = rust_validity.prepare_document(document)
    # Cancelled break does not abstain; the deload does.
    assert "break_in_window" not in prepared["trims"]["exposure"]["abstain"]
    assert "deload_in_window" in prepared["trims"]["exposure"]["abstain"]


def test_profile_overrides_reach_volume_policy() -> None:
    store = _store()
    try:
        settings_profile.save(
            store.connection,
            set_values={
                "volume.landmarks.squat.mev": 8,
                "volume.landmarks.squat.mrv": 20,
                "volume.ledger.set_accounting": "effective",
            },
            effective_from="2026-01-01",
            guard_confirmed=True,
            reason="test volume override reach",
        )
        document = _document(store)
    finally:
        store.close()
    landmarks = {
        row["group"]: row
        for row in document["volume"]["policy"]["volume"]["landmarks"]
    }
    assert landmarks["squat"]["mev"] == 8.0
    assert landmarks["squat"]["mrv"] == 20.0
    # MRV trim states the profile landmark (behaviour fix: the
    # flag-on MRV cap no longer reads the raw document).
    mrv = {row["group"]: row["mrv"] for row in document["trims"]["mrv"]["groups"]}
    assert mrv["squat"] == 20
    assert document["volume"]["policy"]["volume"]["set_accounting"] == "effective"
    assert document["volume"]["policy"]["budget"]["set_accounting"] == "effective"
    prepared = rust_validity.prepare_document(document)
    squat = next(
        row for row in prepared["under_mev"]["groups"] if row["group"] == "squat"
    )
    assert squat["mev"] == 8.0


@pytest.mark.parametrize(
    "tamper",
    [
        lambda doc: doc["constraints"]["spinal"].update(spent=99.0),
        lambda doc: doc["under_mev"].update(groups=[]),
        lambda doc: doc["trims"]["exposure"].update(signal="high"),
        lambda doc: doc["trims"]["spinal"].update(prior_cost=0.0),
        lambda doc: doc["constraints"]["volume"]["groups"][0].update(done_sets=0.0),
        lambda doc: doc["trims"]["mrv"]["groups"][0].update(prior_sets=0),
        lambda doc: doc["volume"]["policy"]["volume"].update(managed_keys=["nope"]),
        lambda doc: doc["volume"]["policy"]["volume"].update(keys=["nope"]),
        lambda doc: doc["volume"]["policy"]["volume"]["landmarks"].pop(0),
        lambda doc: doc["volume"]["breaks"].append(
            {"break_id": 999, "starts_on": "2026-10-19",
             "ends_on": "2026-10-25", "cancels_break_id": 12345}
        ),
        lambda doc: doc["volume"]["policy"]["budget"]["weekly_target"].reverse(),
        lambda doc: doc["trims"]["mrv"]["groups"][0].update(mrv=999),
        lambda doc: doc["trims"]["spinal"].update(cap=999.0),
        lambda doc: doc["volume"]["exercise_projection"]["ssb_squat"].update(
            volume_target_key="core"
        ),
    ],
)
def test_checker_rejects_supplied_derived_and_malformed_volume(tamper) -> None:
    store = _store()
    try:
        document = _document(store)
    finally:
        store.close()
    tampered = copy.deepcopy(document)
    tamper(tampered)
    with pytest.raises(ValueError):
        rust_validity.prepare_document(tampered)


def test_checker_tampered_raw_rows_change_derivation() -> None:
    store = _store()
    try:
        document = _document(store)
    finally:
        store.close()
    baseline = rust_validity.prepare_document(document)
    tampered = copy.deepcopy(document)
    tampered["volume"]["exemptions"].append(
        {"effective_on": "2026-11-03", "pattern": "squat", "sets": 2}
    )
    prepared = rust_validity.prepare_document(tampered)
    base_target = next(
        row["target_sets"]
        for row in baseline["constraints"]["volume"]["groups"]
        if row["group"] == "squat"
    )
    new_target = next(
        row["target_sets"]
        for row in prepared["constraints"]["volume"]["groups"]
        if row["group"] == "squat"
    )
    assert new_target == pytest.approx(base_target - 2.0)


def test_core_output_validates_against_checker_derivation() -> None:
    """The Rust core and the independent checker derive the same
    volume facts: core output over the synthetic document is
    checker-valid (the checker re-derives from raw rows)."""
    import json
    import subprocess
    from pathlib import Path

    cli = Path(__file__).resolve().parents[1] / "rust" / "target" / "release" / "resolver-cli"
    if not cli.exists():
        pytest.skip("release resolver-cli not built")
    store = _store()
    try:
        document = _document(store)
    finally:
        store.close()
    result = subprocess.run(
        [str(cli)], input=json.dumps(document), capture_output=True,
        text=True, timeout=60, check=False,
    )
    assert result.returncode == 0, result.stdout
    output = json.loads(result.stdout)
    assert output["schema_version"] == 27
    assert rust_validity.validate_output(document, output) == []

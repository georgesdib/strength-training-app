"""P2 exporter (issue #80): synthetic database in, resolver input document out.

All data here is invented: an in-memory store, a synthetic profile and
synthetic ratings. No real history is read or committed.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from conftest import make_training

from strength_coach.features import dwell as dwell_feature
from strength_coach.prescribe import rust_validity
from strength_coach.rules.context import History
from strength_coach.store import db, importer, repositories

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "export_resolver_input_tool", ROOT / "tools" / "export_resolver_input.py"
)
assert SPEC is not None and SPEC.loader is not None
exporter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(exporter)

FOR_DATE = "2026-11-02"


def _synthetic_store(competition_date: str | None = None) -> db.Store:
    store = db.Store(":memory:")
    repositories.append_athlete_profile(
        store.connection,
        effective_from="2026-01-01",
        max_session_minutes=90,
        competition_date=competition_date,
    )
    repositories.append_exercise_suitability(
        store.connection,
        exercise_id="ssb_squat",
        rated_on="2026-10-30",
        can_do=True,
        will_do=True,
        feels_bad=False,
    )
    repositories.append_exercise_suitability(
        store.connection,
        exercise_id="front_squat",
        rated_on="2026-10-30",
        can_do=False,
        will_do=True,
        feels_bad=False,
    )
    return store


def _slot(document: dict, slot_id: str) -> dict:
    return next(slot for slot in document["slots"] if slot["id"] == slot_id)


def test_exports_full_document_for_synthetic_session() -> None:
    store = _synthetic_store()
    try:
        document = exporter.build_document(
            store.connection, for_date=FOR_DATE, session_type="squat"
        )
    finally:
        store.close()

    assert document["schema_version"] == 33
    # e1RM rep caps travel as supplied policy (thresholds YAML via
    # the profile), never as a core/checker constant.
    assert document["history"]["e1rm_policy"]["max_reliable_reps"] == 10
    assert document["history"]["e1rm_policy"]["max_usable_reps"] == 20
    # History flags travel as a typed name list, not stored text.
    for rows in document["history"].values():
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and "flags" in row:
                    assert isinstance(row["flags"], list)
    assert document["session"] == {
        "date": FOR_DATE,
        "session_type": "squat",
        "hinge_day_by_type": {
            "squat": False,
            "hinge": True,
            "bench_squat": False,
            "bench_hinge": True,
        },
    }
    # JSON-serialisable exactly as the Rust core will read it.
    json.dumps(document)

    main = _slot(document, "squat_main")
    assert main["role"] == "main"
    assert main["essential"] is True
    assert main["permitted_patterns"] == ["squat"]
    assert main["scheme"]["sets"] >= 1
    candidate_ids = [c["exercise_id"] for c in main["candidates"]]
    # Collection membership is canonical (pattern, then exercise id).
    assert candidate_ids == sorted(candidate_ids)
    # Raw pool: the cannot-do candidate stays, with the facts that exclude it.
    assert "front_squat" in candidate_ids
    front = next(c for c in main["candidates"] if c["exercise_id"] == "front_squat")
    # Safety facts are core-derived from raw rows (schema v19,
    # issue #98 PR 2): the rating travels as a row, and the
    # checker's independent preparation restates the derivation.
    assert "suitability" not in front
    rating = next(
        row for row in document["safety"]["suitability_rows"]
        if row["exercise_id"] == "front_squat"
    )
    assert rating["can_do"] is False
    prepared = rust_validity.prepare_document(document)
    prepared_main = _slot(prepared, "squat_main")
    prepared_front = next(
        c for c in prepared_main["candidates"] if c["exercise_id"] == "front_squat"
    )
    assert prepared_front["suitability"]["can_do"] is False

    ssb = next(c for c in main["candidates"] if c["exercise_id"] == "ssb_squat")
    assert ssb["pattern"] == "squat"
    assert ssb["volume_target_key"] == "squat"
    assert "lift_group_family" not in ssb  # removed in schema v20 (#113 stage 2)
    assert ssb["primary_muscles"]
    # Per-exposure units (option B): the SSB squat is known not to count
    # towards the spinal cap (not high-fatigue-spinal), so 0.0 — while a
    # counting candidate carries its base cost.
    assert ssb["spinal_cost"] == 0.0
    competition = next(
        c for c in main["candidates"] if c["exercise_id"] == "competition_squat"
    )
    assert competition["spinal_cost"] == 1.0
    assert ssb["stimulus_rating"] == 3
    # Issue #98 PR 1: exposure, top-set eligibility and continuity are
    # core-derived from raw facts, so they are not on the wire.
    for field in (
        "exposure", "top_set_would_apply", "top_set_lift_ineligible", "continuity",
        "suitability", "vetoed", "veto_reason", "injury_excluded",
        "pattern_disabled", "injury_regions", "back_flare_policy",
        "dwell_count", "last_choice_date", "e1rm_basis",
        "load_adjustment", "decay_factor", "load_fact",
    ):
        assert field not in ssb
    prepared_ssb = next(
        c for c in prepared_main["candidates"] if c["exercise_id"] == "ssb_squat"
    )
    assert prepared_ssb["injury_regions"] == []
    assert main["previous_choice"] is None
    assert ssb["selection_tax"]["axial"] == 2
    assert ssb["demands"]["axial_spinal"] == "high"
    assert prepared_ssb["dwell_count"] == 0
    assert prepared_ssb["last_choice_date"] is None
    assert document["history"]["candidate_days"]["ssb_squat"] == []
    assert prepared_ssb["suitability"] == {
        "can_do": True, "will_do": True, "feels_bad": False,
    }
    # No synthetic history: the e1RM basis is unknown, never invented.
    assert prepared_ssb["e1rm_basis"] is None
    assert ssb["load_increment_kg"] is not None
    # Stub fields removed (issue #105): the schema carries neither.
    assert "equipment" not in ssb
    assert "top_set_safety_override" not in ssb

    # Unrated candidates have no rating row, distinct from a rating.
    rated_ids = {
        row["exercise_id"] for row in document["safety"]["suitability_rows"]
    }
    unrated = [
        c for c in main["candidates"] if c["exercise_id"] not in rated_ids
    ]
    assert unrated
    assert all(
        c["suitability"] is None
        for c in prepared_main["candidates"]
        if c["exercise_id"] not in rated_ids
    )

    assert document["choose_one_groups"]
    grouped = {alt for g in document["choose_one_groups"] for alt in g["slot_ids"]}
    assert grouped <= {slot["id"] for slot in document["slots"]}

    constraints = document["constraints"]
    assert "squat" in constraints["required_patterns"]
    assert constraints["spinal"]["cap"] == 6.0
    # Spent is core-derived from the raw volume history (schema
    # v22, issue #98 PR 4); the checker restates it as 0.0 here.
    assert "spent" not in constraints["spinal"]
    assert prepared["constraints"]["spinal"]["spent"] == 0.0
    assert constraints["spinal"]["set_factors"]
    assert constraints["spinal"]["intensity_factors"]
    assert constraints["time_target_minutes"] == 90
    assert constraints["top_set"]["intent"] in ("off", "preferred", "required")
    # Issue #98 PR 1: the competition window and top-set RIR are
    # core-derived; the raw RIR policy travels instead.
    assert constraints["top_set"]["rir_by_scheme"] == {"maximal": 1, "strength": 2}
    assert constraints["top_set"]["default_rir"] == 2
    assert "top_rir" not in constraints["top_set"]
    assert "blockers" not in constraints["top_set"]
    # Programme facts are always present in v7, even with no anchor /
    # no observed landmark history.
    assert "undulation" in document
    # Deload facts (schema v23, #98 PR 5): no supplied decision;
    # the exporter emits the profile-resolved policy plus bounded
    # raw schedule rows (exporter-alone presentation "none"), and
    # the checker derives nothing for it.
    assert "applied" not in document["deload"]
    assert "suggestion" not in document["deload"]
    assert document["deload"]["policy"]["scheduled"]["every_weeks"] == 6
    assert document["deload"]["policy"]["reactive"]["local"][
        "scope_confidences"
    ] == ["likely", "strong"]
    assert document["deload"]["schedule"]["presentation"] == "none"
    assert document["safety"]["load_weights"] == {"direct": 2, "indirect": 1}
    assert document["deload"]["config"]["load_multiplier"] == 0.9
    assert document["deload"]["config"]["primary_rir_cap"] == 4
    assert prepared_ssb["load_adjustment"]["injury_ceiling"] == 1.0
    assert prepared_ssb["load_adjustment"]["lift_components"] == {}
    # Typed load facts (schema v15): no history/basis is an
    # explicit unknown; power work states its quality-stop shape;
    # no separate accessory-fallback length exists in the document.
    assert prepared_ssb["load_fact"]["kind"] == "unknown"
    assert prepared_ssb["load_fact"]["unknown_reason"] == "no_e1rm_basis"
    power = _slot(prepared, "power")
    assert power["candidates"][0]["load_fact"]["kind"] == "power_quality"
    assert document["session_fit"]["accessory_fallback_enabled"] is True
    assert "accessory_fallback_target_minutes" not in document["session_fit"]["config"]
    assert document["session_fit"]["config"]["default_target_minutes"] == 45
    assert document["under_mev"]["enabled"] is True
    assert document["under_mev"]["add_sets"] == 1
    assert document["under_mev"]["allow_main_top_up"] is True
    assert all("dup" not in slot for slot in document["slots"])
    assert all(slot["allow_top_set"] is True for slot in document["slots"])
    # Raw calendar/DUP/competition facts travel; their derivation is core-owned.
    assert document["calendar"]["competition_date"] is None
    assert document["calendar"]["block_start_date"] is None
    assert document["undulation"]["enabled"] is True
    assert document["undulation"]["cycle_weeks"] == 4
    assert document["settings"]["competition"] == {
        "override_enabled": True, "peak_weeks": 4, "taper_days": 7,
    }
    # DEC-RESOLVER-14 absorbed-bump limit: YAML policy supplied in
    # the document, required by the core (no compiled default).
    assert constraints["top_set"]["max_absorbed_rir_bump"] == 1
    # Core-owned modifier inputs only; unknown flare stays null,
    # never assumed favourable. The calibration fact (schema v14)
    # is always present: no synthetic returns, so every band is
    # insufficient and carries no factor (fixed rule kept), with
    # the YAML gates stamped for core/checker re-derivation.
    assert "flare" not in document["modifiers"]
    assert prepared["modifiers"]["flare"] is None
    # Raw safety block: bounded rows + resolved YAML policy.
    safety = document["safety"]
    assert safety["symptom_rows"] == []
    assert safety["constraint_rows"] == []
    assert safety["flare_policy"]["back_region"] == "low_back"
    assert safety["flare_policy"]["mild_max_level"] == 1
    assert safety["load_ceiling"] == {"direct": 0.5, "indirect": 0.6}
    assert safety["patterns"]["squat"] == {"enabled": True, "power": False}
    assert any(
        region["region"] == "shoulder" and region["irritants"]["exercises"]
        for region in safety["injury_regions"]
    )
    assert document["modifiers"] == {}
    calibration = prepared["modifiers"]["continuity_calibration"]
    assert calibration["n_total"] == 0
    assert calibration["confidence"] == 0.95
    assert calibration["min_returns_per_band"] == 5
    assert calibration["min_total_returns"] == 12
    assert calibration["allow_relax_fixed"] is True
    for band in ("short", "medium", "long"):
        estimate = calibration["bands"][band]
        assert estimate["status"] == "insufficient"
        assert estimate["factor"] is None
        assert estimate["n"] == 0
        assert estimate["reason"]
    assert document["settings"]["modifiers"]["continuity_short_gap_days"] == 14
    # Ledger groups state the managed keys only (derived from the
    # weekly-target order and landmarks); done/target/band are
    # core-derived (schema v22) and restated by the checker.
    ledger = [
        row["group"]
        for row in document["volume"]["policy"]["budget"]["weekly_target"]
    ]
    landmark_groups = {
        row["group"]
        for row in document["volume"]["policy"]["volume"]["landmarks"]
    }
    assert constraints["volume"]["groups"] == [
        {"group": key}
        for key in ledger if key in landmark_groups
    ]
    assert "band_low_total_sets" not in constraints["volume"]
    prepared_volume = prepared["constraints"]["volume"]
    volume_groups = {row["group"]: row for row in prepared_volume["groups"]}
    assert volume_groups["squat"]["done_sets"] == 0.0
    assert volume_groups["squat"]["target_sets"] > 0
    assert (
        prepared_volume["band_low_total_sets"]
        < prepared_volume["band_high_total_sets"]
    )

    settings = document["settings"]
    assert settings["dwell"]["target"] >= 1
    # Seed is optional: absent unless the caller pins it.
    assert settings["dwell"]["seed"] is None
    assert settings["node_budget"] == 250_000
    assert settings["role_quality"]["criteria"]["main"][0] == "specificity"
    assert settings["role_quality"]["exposure"]["heavy_band"] == 0.80
    assert settings["eligibility"]["unrated_mode"] in ("confirm", "exclude")
    # No invented taper/readiness constants reach the core; deload
    # arithmetic constants are the YAML config block above, and the
    # injury/per-lift bands/weights are thresholds YAML.
    assert not {
        "readiness_step_fraction", "readiness_max_steps",
        "deload_load_multiplier", "deload_rir_add", "taper_load_multiplier",
    } & set(settings["modifiers"])
    assert settings["load_adjustment"]["factor_bands"][1] == {
        "min_score": 0.6, "factor": 0.95, "rir_bump": 1,
    }
    assert settings["load_adjustment"]["lift_corroborating"] == ["e1rm", "vbt"]
    assert settings["modifiers"]["max_factor"] == 1.0
    assert settings["modifiers"]["min_factor"] == 0.75
    assert settings["modifiers"]["continuity_anchor_max_excess"] == 0.0
    assert settings["dwell"]["exploration_floor"] == 0.10
    assert settings["modifiers"]["continuity_long_gap_days"] == 56
    # Back-flare/stack/trim facts (schema v8, #96 PR B): no flare in
    # the synthetic store, candidate policy/bodyweight/decay facts,
    # YAML stack floor and trim facts from config/history.
    assert "back_flare" not in document
    assert prepared["back_flare"] is None
    assert prepared_ssb["back_flare_policy"] == "none"
    assert ssb["bodyweight"] is False
    assert prepared_ssb["decay_factor"] == 1.0
    assert settings["modifiers"]["automatic_load_stack_floor"] == 0.80
    trims = document["trims"]
    assert trims["exposure"]["enabled"] is False
    assert trims["exposure"]["max_sets_per_session"] == 2
    assert trims["exposure"]["floor_sets"] == 1
    assert trims["mrv"]["enabled"] is True
    assert any(row["group"] == "squat" and row["mrv"] > 0
               for row in trims["mrv"]["groups"])
    assert trims["spinal"]["cap"] == 6.0
    assert "prior_cost" not in trims["spinal"]
    assert prepared["trims"]["spinal"]["prior_cost"] == 0.0
    assert trims["spinal"]["set_factors"]
    assert trims["spinal"]["intensity_factors"]
    # Session-fit facts (schema v9, #96 PR C): YAML constants
    # supplied fail-fast, neutral request, candidate sign facts.
    fit = document["session_fit"]
    assert fit["technique"] == {
        "requested": False, "include_main": True, "patterns": None,
        "pattern_note": None, "load_multiplier": 0.9,
        "rir_floor": 3, "rir_cap": 4,
    }
    assert fit["minimum"]["requested"] is False
    assert fit["time_fit"]["enabled"] is True
    assert fit["time_fit"]["target_minutes"] == (
        document["constraints"]["time_target_minutes"]
    )
    assert fit["config"]["targets_minutes"] == [30, 45, 60]
    assert fit["config"]["warmup_set_seconds"] == 30
    assert prepared_ssb["load_fact"]["kind"] in {
        "e1rm", "bodyweight", "power_quality", "double_progression",
        "time_based", "not_loadable", "latest_load", "unknown",
    }
    assert ssb["direct_erector"] is False
    assert ssb["rounding_increment_kg"] > 0
    assert "prior_mix" not in trims["spinal"]
    assert prepared["trims"]["spinal"]["prior_mix"] == []
    assert settings["time"]["warmup_set_seconds"] == 30.0
    assert settings["warmup"]["percents"]
    assert settings["time"]["set_seconds"] > 0


def test_seed_and_node_budget_are_caller_supplied() -> None:
    store = _synthetic_store()
    try:
        document = exporter.build_document(
            store.connection,
            for_date=FOR_DATE,
            session_type="hinge",
            seed=42,
            node_budget=1234,
        )
    finally:
        store.close()
    assert document["settings"]["dwell"]["seed"] == 42
    assert document["settings"]["node_budget"] == 1234
    assert document["session"]["session_type"] == "hinge"


def test_unknown_session_type_is_rejected() -> None:
    store = _synthetic_store()
    try:
        with pytest.raises(ValueError, match="unknown session type"):
            exporter.build_document(
                store.connection, for_date=FOR_DATE, session_type="cardio"
            )
    finally:
        store.close()


def test_exporter_document_matches_rust_fixture_shape() -> None:
    """Top-level and candidate keys match the committed synthetic fixture,
    which the Rust core parses with deny_unknown_fields."""
    fixture = json.loads(
        (ROOT / "rust" / "fixtures" / "session-input.json").read_text(encoding="utf-8")
    )
    store = _synthetic_store()
    try:
        document = exporter.build_document(
            store.connection, for_date=FOR_DATE, session_type="squat"
        )
    finally:
        store.close()
    assert set(document) == set(fixture)
    assert set(document["constraints"]) == set(fixture["constraints"])
    assert set(document["settings"]) == set(fixture["settings"])
    fixture_candidate = fixture["slots"][1]["candidates"][0]
    exported_candidate = _slot(document, "squat_main")["candidates"][0]
    assert set(exported_candidate) == set(fixture_candidate)
    assert set(_slot(document, "squat_main")) == set(fixture["slots"][1])


def test_spinal_base_cost_gates() -> None:
    """Base cost gates (scaled in core, issue #105): non-counting
    and excluded exercises are 0, unknown base cost is null."""
    assert exporter._spinal_base_cost(
        "mystery",
        entity={"pattern": "hinge", "high_fatigue_spinal": True},
        costs={},
        excluded_patterns=[],
    ) is None
    assert exporter._spinal_base_cost(
        "light",
        entity={"pattern": "squat", "high_fatigue_spinal": False, "spinal_cost": 0.5},
        costs={},
        excluded_patterns=[],
    ) == 0.0
    assert exporter._spinal_base_cost(
        "swing",
        entity={"pattern": "hinge_ballistic", "high_fatigue_spinal": True, "spinal_cost": 1.0},
        costs={},
        excluded_patterns=["hinge_ballistic"],
    ) == 0.0

def test_previous_choice_carries_specificity_facts() -> None:
    taxonomy = {
        "ssb_squat": {
            "pattern": "squat",
            "primary_muscles": ["quadriceps", "glutes"],
        }
    }

    previous = exporter._previous_choice(
        "ssb_squat", taxonomy=taxonomy, registry=None
    )
    assert previous == {
        "exercise_id": "ssb_squat",
        "pattern": "squat",
        "volume_target_key": "squat",
        "primary_muscles": ["quadriceps", "glutes"],
    }
    assert (
        exporter._previous_choice(None, taxonomy=taxonomy, registry=None)
        is None
    )


def _shoulder_flare_store(created_at: str) -> db.Store:
    store = _synthetic_store()
    store.connection.execute(
        "INSERT INTO symptom_log (logged_on, timing, region, level, created_at) "
        "VALUES ('2026-11-01', 'pre_session', 'shoulder', 2, ?)",
        (created_at,),
    )
    store.connection.commit()
    return store


def test_injury_entered_after_export_date_does_not_exclude() -> None:
    """Issue #80 P3: a current injury must not empty a past session's pool.

    The flare is dated before the export date but was entered after it;
    known-as-of semantics keep it out of the retrospective document.
    """
    store = _shoulder_flare_store("2026-12-20T09:00:00Z")
    try:
        document = exporter.build_document(
            store.connection, for_date=FOR_DATE, session_type="squat"
        )
    finally:
        store.close()
    bench = _slot(document, "bench_support")
    assert bench["candidates"]
    # The raw row travels (dated state may read it); the
    # known-as-of derivation does not activate the region.
    assert any(
        row["region"] == "shoulder" for row in document["safety"]["symptom_rows"]
    )
    prepared = rust_validity.prepare_document(document)
    prepared_bench = _slot(prepared, "bench_support")
    assert not any(c["injury_excluded"] for c in prepared_bench["candidates"])
    assert prepared["settings"]["injury_preference"]["active_regions"] == []


def test_injury_known_on_export_date_still_excludes() -> None:
    store = _shoulder_flare_store("2026-11-01T09:00:00Z")
    try:
        document = exporter.build_document(
            store.connection, for_date=FOR_DATE, session_type="squat"
        )
    finally:
        store.close()
    prepared = rust_validity.prepare_document(document)
    bench = _slot(prepared, "bench_support")
    assert bench["candidates"]
    assert all(c["injury_excluded"] for c in bench["candidates"])


def test_node_budget_default_comes_from_settings_yaml() -> None:
    # The default is YAML policy (settings-defaults), profile-overridable;
    # the exporter compiles in no budget of its own.
    from strength_coach.utils import config_io

    assert not hasattr(exporter, "DEFAULT_NODE_BUDGET")
    defaults, _source = config_io.load_yaml("settings_defaults")
    assert defaults["defaults"]["rust_resolver.node_budget"] == 250_000
    store = _synthetic_store()
    try:
        document = exporter.build_document(
            store.connection, for_date=FOR_DATE, session_type="squat"
        )
    finally:
        store.close()
    assert document["settings"]["node_budget"] == 250_000


def test_candidate_days_reconstructed_as_of() -> None:
    """Dwell counts travel from the mutable host state; candidate days
    still drive the core/checker last-used date. Voided sessions and
    later days do not vote."""
    store = _synthetic_store()
    try:
        _insert_performed_set(
            store, session_id="synthetic-d1", date="2026-10-01",
            exercise_id="ssb_squat", load=100.0,
        )
        _insert_performed_set(
            store, session_id="synthetic-d2", date="2026-10-08",
            exercise_id="ssb_squat", load=100.0,
        )
        _insert_performed_set(
            store, session_id="synthetic-voided", date="2026-10-15",
            exercise_id="ssb_squat", load=100.0,
        )
        store.connection.execute(
            "UPDATE session SET voided = 1 WHERE session_id = 'synthetic-voided'"
        )
        store.connection.commit()
        dwell_feature.set_count(store.connection, "ssb_squat", 2)
        document = exporter.build_document(
            store.connection, for_date=FOR_DATE, session_type="squat"
        )
    finally:
        store.close()
    assert document["history"]["candidate_days"]["ssb_squat"] == [
        "2026-10-01", "2026-10-08",
    ]
    assert document["history"]["dwell_counts"]["ssb_squat"] == 2
    prepared = rust_validity.prepare_document(document)
    ssb = next(
        c for c in _slot(prepared, "squat_main")["candidates"]
        if c["exercise_id"] == "ssb_squat"
    )
    assert ssb["dwell_count"] == 2
    assert ssb["last_choice_date"] == "2026-10-08"


def test_repeated_builds_identical_and_see_new_rows() -> None:
    """No history-derived cache: identical inputs export byte-identical
    documents, and rows written between builds in the same process
    (rating, e1RM override, withdrawal) are visible immediately."""
    store = _synthetic_store()
    try:
        first = exporter.build_document(
            store.connection, for_date=FOR_DATE, session_type="squat", seed=42
        )
        second = exporter.build_document(
            store.connection, for_date=FOR_DATE, session_type="squat", seed=42
        )
        assert json.dumps(second, indent=2) == json.dumps(first, indent=2)

        repositories.append_exercise_suitability(
            store.connection,
            exercise_id="front_squat",
            rated_on="2026-11-01",
            can_do=True,
            will_do=True,
            feels_bad=False,
        )
        repositories.append_e1rm_override(
            store.connection,
            exercise_id="ssb_squat",
            e1rm_kg=200.0,
            effective_from="2026-11-01",
            reason="synthetic",
        )
        store.connection.commit()
        third = exporter.build_document(
            store.connection, for_date=FOR_DATE, session_type="squat", seed=42
        )
        rating = next(
            row for row in third["safety"]["suitability_rows"]
            if row["exercise_id"] == "front_squat"
        )
        assert rating["can_do"] is True
        assert any(
            row["exercise_id"] == "ssb_squat"
            for row in third["history"]["overrides"]
        )
        prepared_third = rust_validity.prepare_document(third)
        ssb = next(
            c for c in _slot(prepared_third, "squat_main")["candidates"]
            if c["exercise_id"] == "ssb_squat"
        )
        assert ssb["e1rm_basis"]["selector"] == "override"
        assert ssb["e1rm_basis"]["kg"] > 0

        repositories.append_e1rm_withdrawal(
            store.connection,
            exercise_id="ssb_squat",
            effective_from=FOR_DATE,
            reason="synthetic",
        )
        store.connection.commit()
        fourth = exporter.build_document(
            store.connection, for_date=FOR_DATE, session_type="squat", seed=42
        )
        assert fourth["history"]["withdrawals"]
        prepared_fourth = rust_validity.prepare_document(fourth)
        ssb = next(c for c in _slot(prepared_fourth, "squat_main")["candidates"]
                   if c["exercise_id"] == "ssb_squat")
        assert ssb["e1rm_basis"] is None
    finally:
        store.close()


def _insert_performed_set(
    store: db.Store, *, session_id: str, date: str, exercise_id: str, load: float
) -> None:
    conn = store.connection
    conn.execute(
        "INSERT INTO session (session_id, occurred_on, workout_label, set_count, "
        "working_set_count, exercise_count, main_lifts, session_type, source) "
        "VALUES (?, ?, 'synthetic', 1, 1, 1, '[]', 'squat', 'workout')",
        (session_id, date),
    )
    conn.execute(
        "INSERT INTO raw_row (table_name, source_row, file_sha256, payload) "
        "VALUES ('training', ?, ?, '{}')",
        (sum(session_id.encode()), f"synthetic-{session_id}"),
    )
    raw_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO clean_set (raw_id, session_id, occurred_on, exercise_id, "
        "raw_exercise, load_kg, load_basis, reps, reps_unit, rir, rir_source, "
        "velocity_present, is_working_set, flags) VALUES "
        "(?, ?, ?, ?, ?, ?, 'external', 5, 'reps', 2, 'logged', 0, 1, '[]')",
        (raw_id, session_id, date, exercise_id, exercise_id, load),
    )
    conn.commit()


def test_e1rm_basis_uses_window_not_whole_history() -> None:
    """The bounded history frame must not change the basis: a heavy set
    outside the e1RM window is ignored, the recent set inside it is
    the basis (the selector itself discards out-of-window sets)."""
    store = _synthetic_store()
    try:
        _insert_performed_set(
            store, session_id="synthetic-old", date="2026-01-05",
            exercise_id="ssb_squat", load=200.0,
        )
        _insert_performed_set(
            store, session_id="synthetic-recent", date="2026-10-26",
            exercise_id="ssb_squat", load=100.0,
        )
        document = exporter.build_document(
            store.connection, for_date=FOR_DATE, session_type="squat", seed=42
        )
    finally:
        store.close()
    # The old set is outside the e1RM window bound and does not
    # travel in e1rm_sets at all.
    assert all(
        row["date"] >= "2026-08-10"
        for row in document["history"]["e1rm_sets"]
    )
    prepared = rust_validity.prepare_document(document)
    basis = next(c for c in _slot(prepared, "squat_main")["candidates"]
                 if c["exercise_id"] == "ssb_squat")["e1rm_basis"]
    assert basis is not None
    assert basis["age_days"] == 7
    # 100 kg x 5 @ RIR 2 is ~123 kg e1RM before decay; the old 200 kg
    # set would put it near 246 kg if the window bound leaked it in.
    assert 100.0 < basis["kg"] < 140.0


def test_competition_taper_blocks_top_set_without_load_multiplier() -> None:
    """#88: Python taper only withholds top-set structure. The exporter
    wires the blocker from the competition window; no taper modifier
    or load multiplier exists in the document to move a load."""
    store = _synthetic_store(competition_date="2026-11-08")  # 6 days out
    try:
        document = exporter.build_document(
            store.connection, for_date=FOR_DATE, session_type="squat"
        )
    finally:
        store.close()
    prepared = rust_validity._prepare_document(document)
    assert document["calendar"]["competition_date"] == "2026-11-08"
    assert prepared["constraints"]["top_set"]["blockers"]["taper"] is True
    assert "taper" not in document["modifiers"]
    assert "taper_load_multiplier" not in document["settings"]["modifiers"]


def test_competition_peak_pins_top_rir_to_one() -> None:
    """#88: peak window resolves top-set RIR 1, as Python does."""
    store = _synthetic_store(competition_date="2026-11-20")  # 18 days out
    try:
        document = exporter.build_document(
            store.connection, for_date=FOR_DATE, session_type="squat"
        )
    finally:
        store.close()
    prepared = rust_validity._prepare_document(document)
    top_set = prepared["constraints"]["top_set"]
    assert top_set["blockers"]["taper"] is False
    assert top_set["top_rir"] == 1


def test_no_competition_date_is_neutral() -> None:
    store = _synthetic_store()
    try:
        document = exporter.build_document(
            store.connection, for_date=FOR_DATE, session_type="squat"
        )
    finally:
        store.close()
    prepared = rust_validity._prepare_document(document)
    top_set = prepared["constraints"]["top_set"]
    assert top_set["blockers"]["taper"] is False
    assert top_set["top_rir"] is None or top_set["top_rir"] >= 1


def _programme_store() -> db.Store:
    """Synthetic store in DUP cycle week 3 at FOR_DATE (issue #96).

    Block anchor 2026-10-19 plus trained sessions in three ISO weeks
    (the dated-state index counts trained weeks, not calendar weeks)
    puts 2026-11-02 in cycle week 3: main maximal, accessory accessory.
    """
    store = db.Store(":memory:")
    repositories.append_athlete_profile(
        store.connection,
        effective_from="2026-01-01",
        max_session_minutes=90,
        block_start_date="2026-10-19",
    )
    for index, date in enumerate(("2026-10-19", "2026-10-26", FOR_DATE)):
        store.connection.execute(
            "INSERT INTO session (session_id, occurred_on, set_count, "
            "exercise_count) VALUES (?, ?, 1, 1)",
            (f"synthetic-programme-{index}", date),
        )
    store.connection.commit()
    return store


def test_exporter_dup_facts_week_three_maximal() -> None:
    """#96: exporter resolves DUP; core applies it per chosen candidate."""
    store = _programme_store()
    try:
        document = exporter.build_document(
            store.connection, for_date=FOR_DATE, session_type="hinge"
        )
    finally:
        store.close()
    # Raw DUP policy/calendar travels; the core derives the session plan.
    assert document["undulation"]["enabled"] is True
    assert document["undulation"]["cycle_weeks"] == 4
    assert any(
        entry["week"] == 3
        and entry["plan"] == [
            {"layer": "main", "scheme_name": "maximal"},
            {"layer": "accessory", "scheme_name": "accessory"},
        ]
        for entry in document["undulation"]["weeks"]
    )
    assert document["calendar"]["block_start_date"] == "2026-10-19"
    assert document["calendar"]["session_dates"] == [
        "2026-10-19", "2026-10-26", FOR_DATE,
    ]
    for slot in document["slots"]:
        assert "dup" not in slot
    prepared = rust_validity._prepare_document(document)
    assert prepared["undulation"] == {
        "cycle_week": 3,
        "plan": [
            {"layer": "main", "scheme_name": "maximal"},
            {"layer": "accessory", "scheme_name": "accessory"},
        ],
    }
    # Power never undulates.
    assert _slot(prepared, "power")["dup"] is None
    hinge = _slot(prepared, "hinge_main")["dup"]
    assert hinge["layer"] == "main"
    assert hinge["scheme_name"] == "maximal"
    assert (hinge["reps_low"], hinge["reps_high"]) == (1, 3)
    assert hinge["fallback_name"] == "strength"
    assert (hinge["fallback_reps_low"], hinge["fallback_reps_high"]) == (3, 5)
    assert hinge["top_rir"] == 1
    assert hinge["fallback_top_rir"] == 2
    # YAML-owned maximal-hinge allowlist travels as override facts;
    # accessory/risk hinges stay excluded with no override.
    assert hinge["override_exercise_ids"] == [
        "conventional_deadlift", "sumo_deadlift", "trap_bar_deadlift"
    ]
    assert "rdl" in hinge["excluded_exercise_ids"]
    assert "rdl" not in hinge["override_exercise_ids"]
    assert "trap_bar_deadlift" in hinge["warning_exercise_ids"]
    bench = _slot(prepared, "bench_support")["dup"]
    assert bench["scheme_name"] == "maximal"
    assert bench["warning_exercise_ids"] == []
    row = _slot(prepared, "accessory_row")["dup"]
    assert row["layer"] == "accessory"
    assert row["scheme_name"] == "accessory"
    assert (row["reps_low"], row["reps_high"]) == (8, 12)
    # No observed landmark history: enabled, and the derived
    # obligation groups (schema v22) restate as empty.
    assert document["under_mev"] == {
        "enabled": True, "add_sets": 1, "allow_main_top_up": True,
    }
    assert prepared["under_mev"]["groups"] == []


def test_exporter_under_mev_landmark_facts() -> None:
    """#96: multi-week landmark facts, judged as the Python reducer did."""
    store = _programme_store()
    try:
        # Synthetic history only: horizontal_pull averages 2.0 (< MEV
        # 4.0, under); squat averages 7.0 (within). Three prior weeks.
        for index, date in enumerate(("2026-10-12", "2026-10-19", "2026-10-26")):
            _insert_performed_sets(
                store, session_id=f"synthetic-row-{index}", date=date,
                exercise_id="dumbbell_row", sets=2,
            )
            _insert_performed_sets(
                store, session_id=f"synthetic-squat-{index}", date=date,
                exercise_id="ssb_squat", sets=7,
            )
        document = exporter.build_document(
            store.connection, for_date=FOR_DATE, session_type="hinge"
        )
    finally:
        store.close()
    assert document["under_mev"]["enabled"] is True
    assert "groups" not in document["under_mev"]
    prepared = rust_validity.prepare_document(document)
    groups = {row["group"]: row for row in prepared["under_mev"]["groups"]}
    assert groups["horizontal_pull"] == {
        "group": "horizontal_pull", "mev": 4.0, "average_sets": 2.0,
        "weeks": 3, "status": "under", "blocked_region": None,
    }
    assert groups["squat"]["status"] == "within"
    assert groups["squat"]["average_sets"] == 7.0


def _insert_performed_sets(
    store: db.Store, *, session_id: str, date: str, exercise_id: str, sets: int
) -> None:
    conn = store.connection
    conn.execute(
        "INSERT INTO session (session_id, occurred_on, workout_label, set_count, "
        "working_set_count, exercise_count, main_lifts, session_type, source) "
        "VALUES (?, ?, 'synthetic', ?, ?, 1, '[]', 'hinge', 'workout')",
        (session_id, date, sets, sets),
    )
    for index in range(sets):
        conn.execute(
            "INSERT INTO raw_row (table_name, source_row, file_sha256, payload) "
            "VALUES ('training', ?, ?, '{}')",
            (
                sum(session_id.encode()) * 10 + index,
                f"synthetic-{session_id}-{index}",
            ),
        )
        raw_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO clean_set (raw_id, session_id, occurred_on, exercise_id, "
            "raw_exercise, load_kg, load_basis, reps, reps_unit, rir, rir_source, "
            "velocity_present, is_working_set, flags) VALUES "
            "(?, ?, ?, ?, ?, 20.0, 'external', 8, 'reps', 2, 'logged', 0, 1, '[]')",
            (raw_id, session_id, date, exercise_id, exercise_id),
        )
    conn.commit()


def test_schemes_missing_maximal_hinge_allowlist_fails_fast() -> None:
    """#96: the allowlist is YAML policy; no code default may stand in."""
    import copy

    from strength_coach.prescribe.schemes import SchemeError, Schemes
    from strength_coach.utils import config_io

    raw, _source = config_io.load_yaml("schemes")
    schemes = Schemes.from_document(copy.deepcopy(raw))
    assert schemes.applicable(
        "maximal", exercise_id="trap_bar_deadlift", essential=True,
        maximal_hinge_allowed=True,
    )
    assert not schemes.applicable(
        "maximal", exercise_id="rdl", essential=True,
        maximal_hinge_allowed=True,
    )
    mutated = copy.deepcopy(raw)
    del mutated["maximal_hinge_exercise_ids"]
    with pytest.raises(SchemeError, match="maximal_hinge_exercise_ids"):
        Schemes.from_document(mutated)
    with pytest.raises(SchemeError, match="unknown rep scheme"):
        schemes.get("no_such_scheme")


def test_role_quality_config_change_reaches_document() -> None:
    """#88: role-quality thresholds/classes export from config, not compiled in."""
    from strength_coach.prescribe import role_quality, rust_export
    from strength_coach.utils import config_io

    raw, _source = config_io.load_yaml("role_quality")
    baseline = rust_export._role_quality_settings(
        role_quality.RoleQualityConfig.from_document(raw)
    )
    assert baseline["exposure"]["heavy_band"] == 0.80
    assert baseline["volume_usefulness"]["tolerance"] == 0.15
    assert baseline["role_priority"] == ["main", "secondary", "accessory"]

    mutated = json.loads(json.dumps(raw))
    mutated["exposure"]["heavy_band"] = 0.90
    mutated["exposure"]["e1rm_age_days"]["full"] = 7
    mutated["volume_usefulness"]["tolerance"] = 0.50
    mutated["specificity"]["classes"]["same_lift"] = 9
    mutated["specificity"]["missing"] = 7
    mutated["exposure"]["classes"]["full"] = 5
    mutated["exposure"]["classes"]["missing"] = 4
    changed = rust_export._role_quality_settings(
        role_quality.RoleQualityConfig.from_document(mutated)
    )
    assert changed["exposure"]["heavy_band"] == 0.90
    assert changed["exposure"]["e1rm_full_days"] == 7
    assert changed["volume_usefulness"]["tolerance"] == 0.50
    assert changed["specificity"]["classes"]["same_lift"] == 9
    # Specificity neutral and exposure classes are YAML too, not
    # exporter literals (they used to be restated as 2 / 2-1-0-1).
    assert baseline["specificity"]["missing"] == 2
    assert changed["specificity"]["missing"] == 7
    assert baseline["exposure"]["full"] == 2
    assert baseline["exposure"]["missing"] == 1
    assert changed["exposure"]["full"] == 5
    assert changed["exposure"]["missing"] == 4
    # Criterion order is supplied policy: empty fails fast, no
    # compiled canonical order on either path.
    mutated["criteria"]["main"] = []
    with pytest.raises(ValueError, match="criteria.main"):
        role_quality.RoleQualityConfig.from_document(mutated)


def test_yaml_owned_constants_mutation() -> None:
    """#88: clamp/anchor/stack-floor/dwell-floor are YAML, not code."""
    from strength_coach.prescribe.config import Thresholds
    from strength_coach.prescribe.resolver_settings import ResolverSettings
    from strength_coach.utils import config_io

    raw, _source = config_io.load_yaml("thresholds")
    baseline = Thresholds.from_document(raw)
    assert baseline.core_min_factor == 0.75
    assert baseline.core_max_factor == 1.0
    assert baseline.automatic_load_stack_floor == 0.80
    assert baseline.continuity_anchor_max_excess == 0.0

    mutated = json.loads(json.dumps(raw))
    mutated["modifiers"]["core_min_factor"] = 0.70
    mutated["modifiers"]["core_max_factor"] = 1.02
    mutated["modifiers"]["automatic_load_stack_floor"] = 0.85
    mutated["continuity"]["anchor_max_excess"] = 0.03
    changed = Thresholds.from_document(mutated)
    assert changed.core_min_factor == 0.70
    assert changed.core_max_factor == 1.02
    assert changed.automatic_load_stack_floor == 0.85
    assert changed.continuity_anchor_max_excess == 0.03

    # Dwell exploration floor is its own YAML key, distinct from the
    # last-choice probability that happens to share the 0.1 default.
    defaults, _src = config_io.load_yaml("settings_defaults")
    values = dict(defaults["defaults"])
    assert ResolverSettings.from_values(values).dwell_exploration_floor == 0.10
    values["resolver.dwell.exploration_floor"] = 0.25
    settings = ResolverSettings.from_values(values)
    assert settings.dwell_exploration_floor == 0.25
    assert settings.dwell_probability == 0.1


def test_forced_slot_power_policy_is_yaml_mutable() -> None:
    """Power_patterns + quality-stop wording come from patterns YAML.

    Mutating the gathered patterns document (wording, then removing
    power_jump from power_patterns) must move the exported forced
    slot exactly; no compiled pattern set or wording may intervene.
    """
    import copy
    from dataclasses import replace

    from strength_coach.prescribe import gather, rust_export
    from strength_coach.prescribe.store_view import StoreView
    from strength_coach.utils import config_io

    assert not hasattr(rust_export, "POWER_PATTERNS")
    assert not hasattr(rust_export, "QUALITY_STOP_DEFAULT")
    forced = rust_export.ForcedSlot(
        exercise_id="jump_squats",
        order_index=3,
        sets=3,
        reps_low=3,
        reps_high=5,
        rir_target=2,
        rest_s=120,
        essential=False,
    )

    def exported(mutate) -> dict:
        bundle = gather.load_config_bundle()
        document = copy.deepcopy(config_io.load_yaml("patterns")[0])
        mutate(document)
        bundle = replace(bundle, patterns=document)
        store = _synthetic_store()
        try:
            view = StoreView.from_connection(
                store.connection, FOR_DATE, config=bundle
            )
            doc = rust_export.build_document(
                store.connection,
                for_date=FOR_DATE,
                session_type="squat",
                store=view,
                forced_slot=forced,
            )
        finally:
            store.close()
        return next(s for s in doc["slots"] if s["id"] == "swap-3")

    baseline = exported(lambda doc: None)
    assert baseline["scheme"]["power"] is True
    assert baseline["scheme"]["rir_low"] is None
    assert baseline["scheme"]["quality_stop"] == (
        "Maximal intent; full recovery; stop when jump height or quality drops"
    )

    def reword(doc: dict) -> None:
        doc["quality_stop_default"] = "Mutated stop wording"

    reworded = exported(reword)
    assert reworded["scheme"]["power"] is True
    assert reworded["scheme"]["quality_stop"] == "Mutated stop wording"

    def move_power(doc: dict) -> None:
        doc["power_patterns"] = ["power_throw"]

    moved = exported(move_power)
    assert moved["scheme"]["power"] is False
    assert moved["scheme"]["quality_stop"] is None
    assert moved["scheme"]["rir_low"] == 2


def test_back_flare_facts_export_from_dated_state() -> None:
    """A live low-back flare exports raw rows/policy; derivation is core-owned."""
    store = _synthetic_store()
    try:
        repositories.append_symptom(
            store.connection,
            logged_on="2026-11-01",
            timing="pre_session",
            region="low_back",
            level=2,
        )
        document = exporter.build_document(
            store.connection, for_date=FOR_DATE, session_type="squat"
        )
    finally:
        store.close()
    rows = [
        row for row in document["safety"]["symptom_rows"]
        if row["region"] == "low_back"
    ]
    assert rows and rows[-1]["level"] == 2
    assert rows[-1]["logged_on"] == "2026-11-01"
    # Dose constants are resolved YAML policy; the YAML 0 dose is
    # a bodyweight ceiling, stated as its own kind.
    assert document["safety"]["flare_policy"]["erector_sets"] == 3
    assert document["safety"]["flare_policy"]["erector_dose"] == {
        "kind": "bodyweight"
    }
    prepared = rust_validity.prepare_document(document)
    assert prepared["back_flare"]["level"] == 2
    assert prepared["back_flare"]["severity"] == "full"
    assert prepared["back_flare"]["on"] == "2026-11-01"
    main = _slot(prepared, "squat_main")
    assert all(
        c["back_flare_policy"] in ("hold", "dose", "none")
        for c in main["candidates"]
    )
    assert any(c["back_flare_policy"] == "hold" for c in main["candidates"])


def test_load_fact_shapes_derived_from_history() -> None:
    """Schema v21 fact derivation: every shape, forced hold,
    unknowns — re-derived by the checker from the raw history
    rows exactly as the core derives them."""
    import copy

    fixture = json.loads(
        (ROOT / "rust" / "fixtures" / "session-input.json").read_text(
            encoding="utf-8"
        )
    )

    def derived(mutate) -> dict:
        document = copy.deepcopy(fixture)
        slot = _slot(document, "squat_main")
        candidate = next(
            c for c in slot["candidates"]
            if c["exercise_id"] == "synthetic_ssb_squat"
        )
        document["history"]["overrides"] = []
        candidate["load_increment_kg"] = 2.5
        document["history"]["load_sets"] = [{
            "set_id": 7, "session_id": "s1",
            "exercise_id": "synthetic_ssb_squat", "date": "2026-11-01",
            "load_kg": 47.5, "load_basis": "total", "reps": 12.0,
            "rir": 2.0, "is_working_set": True, "flags": [],
            "velocity_mps": None,
        }]
        document["history"]["progression_policy"][
            "scoped_exercise_ids"
        ] = ["synthetic_ssb_squat"]
        document["history"]["progression_policy"][
            "rep_range_top_by_exercise"
        ]["synthetic_ssb_squat"] = 12
        mutate(slot, candidate, document)
        prepared = rust_validity.prepare_document(document)
        return next(
            c for c in _slot(prepared, "squat_main")["candidates"]
            if c["exercise_id"] == "synthetic_ssb_squat"
        )["load_fact"]

    def double_progression(slot, candidate, document):
        slot["scheme"]["load_source"] = "double_progression"

    fact = derived(double_progression)
    assert fact["kind"] == "double_progression"
    assert fact["decision"] == "add_increment"
    assert fact["base_load_kg"] == 50.0
    assert fact["evidence_ref"] == "set:2026-11-01/7"

    def forced(slot, candidate, document):
        double_progression(slot, candidate, document)
        slot["allow_top_set"] = False

    held = derived(forced)
    assert held["decision"] == "hold_load"
    assert held["base_load_kg"] == 47.5

    latest = derived(lambda slot, candidate, document: None)
    assert latest["kind"] == "latest_load"
    assert latest["base_load_kg"] == 47.5

    def timed(slot, candidate, document):
        candidate["time_based"] = True

    assert derived(timed)["kind"] == "time_based"

    def not_loadable(slot, candidate, document):
        double_progression(slot, candidate, document)
        candidate["loadable"] = False

    assert derived(not_loadable)["kind"] == "not_loadable"

    def bodyweight(slot, candidate, document):
        slot["scheme"]["load_source"] = "bodyweight"
        candidate["bodyweight"] = True

    fact = derived(bodyweight)
    assert fact["kind"] == "bodyweight" and fact["base_load_kg"] == 0.0

    def bodyweight_e1rm(slot, candidate, document):
        candidate["bodyweight"] = True
        candidate["loadable"] = False

    fact = derived(bodyweight_e1rm)
    assert fact["kind"] == "bodyweight" and fact["base_load_kg"] == 0.0

    def power(slot, candidate, document):
        slot["scheme"]["power"] = True

    fact = derived(power)
    assert fact["kind"] == "power_quality"
    assert fact["unknown_reason"] == "power_quality_stop_no_load_target"

    def unknown(slot, candidate, document):
        document["history"]["load_sets"] = []

    fact = derived(unknown)
    assert fact["kind"] == "unknown"
    assert fact["unknown_reason"] == "no_e1rm_basis"


def test_safety_symptom_rows_are_bounded_with_carry_ins() -> None:
    """Schema v19: window rows plus latest carry-ins, never the whole log."""
    store = _synthetic_store()
    try:
        rows = [
            # Old shoulder history: only the latest carry-in may travel.
            ("2026-01-05", "shoulder", 2, "2026-01-05T09:00:00Z"),
            ("2026-02-05", "shoulder", 0, "2026-02-05T09:00:00Z"),
            ("2026-03-05", "shoulder", 1, "2026-03-05T09:00:00Z"),
            # Inside the entry-age window: travels.
            ("2026-11-01", "knee", 1, "2026-11-01T09:00:00Z"),
            # Dated after the session: never travels.
            ("2026-12-01", "knee", 3, "2026-12-01T09:00:00Z"),
        ]
        for logged_on, region, level, created_at in rows:
            store.connection.execute(
                "INSERT INTO symptom_log (logged_on, timing, region, level, created_at) "
                "VALUES (?, 'pre_session', ?, ?, ?)",
                (logged_on, region, level, created_at),
            )
        store.connection.commit()
        document = exporter.build_document(
            store.connection, for_date=FOR_DATE, session_type="squat"
        )
    finally:
        store.close()
    symptom = document["safety"]["symptom_rows"]
    shoulder = [row for row in symptom if row["region"] == "shoulder"]
    assert [row["logged_on"] for row in shoulder] == ["2026-03-05"]
    knee = [row for row in symptom if row["region"] == "knee"]
    assert [row["logged_on"] for row in knee] == ["2026-11-01"]


def test_safety_constraint_rows_include_chain_closure_only() -> None:
    """Matching records plus supersession closure; unrelated stay out."""
    store = _synthetic_store()
    try:
        conn = store.connection
        conn.execute(
            "INSERT INTO athlete_constraint (kind, region, severity, "
            "forbidden_exercises, forbidden_patterns, since, created_at) VALUES "
            "('injury', 'shoulder', 'hard_exclude', '[\"ssb_squat\"]', '[]', "
            "'2026-01-01', '2026-01-01T09:00:00Z')"
        )
        first = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        # Tombstone successor: matches nothing itself, must travel
        # so the core can end the chain.
        conn.execute(
            "INSERT INTO athlete_constraint (kind, region, severity, "
            "forbidden_exercises, forbidden_patterns, supersedes_constraint_id, "
            "retired, created_at) VALUES "
            "('injury', 'shoulder', 'hard_exclude', '[]', '[]', ?, 1, "
            "'2026-10-01T09:00:00Z')",
            (first,),
        )
        # Unrelated record: no pool candidate matches it.
        conn.execute(
            "INSERT INTO athlete_constraint (kind, region, severity, "
            "forbidden_exercises, forbidden_patterns, created_at) VALUES "
            "('injury', 'knee', 'hard_exclude', '[\"no_such_exercise\"]', '[]', "
            "'2026-01-01T09:00:00Z')"
        )
        conn.commit()
        document = exporter.build_document(
            conn, for_date=FOR_DATE, session_type="squat"
        )
    finally:
        store.close()
    rows = document["safety"]["constraint_rows"]
    assert len(rows) == 2
    assert rows[0]["forbidden_exercises"] == ["ssb_squat"]
    assert rows[1]["retired"] is True
    assert rows[1]["supersedes_constraint_id"] == rows[0]["constraint_id"]
    # The tombstone ended the chain before the session: no veto.
    prepared = rust_validity.prepare_document(document)
    main = _slot(prepared, "squat_main")
    ssb = next(c for c in main["candidates"] if c["exercise_id"] == "ssb_squat")
    assert ssb["vetoed"] is False


def test_injury_safety_yaml_missing_keys_fail_fast() -> None:
    """New safety policy keys are YAML-authoritative, no code default."""
    import copy

    from strength_coach.features import injury_signal
    from strength_coach.utils import config_io

    raw, _source = config_io.load_yaml("injuries")
    baseline = injury_signal.InjuryConfig.from_document(copy.deepcopy(raw))
    assert baseline.back_flare_region == "low_back"
    assert baseline.flare_mild_max_level == 1
    for mutate in (
        lambda doc: doc["load_ceiling"].update(excluded_regions=["low_back"]),
        lambda doc: doc.pop("flare_severity"),
        lambda doc: doc["regions"]["low_back"]["policy"].pop("back_flare"),
        lambda doc: doc["flare_severity"].update(full_min_level=3),
    ):
        mutated = copy.deepcopy(raw)
        mutate(mutated)
        with pytest.raises(injury_signal.InjuryConfigError):
            injury_signal.InjuryConfig.from_document(mutated)


def test_history_flags_parse_stored_list_and_fail_fast() -> None:
    from strength_coach.ingest.clean import FLAG_REPS_TYPO
    from strength_coach.prescribe import rust_export

    assert rust_export._history_flags('["REPS_TYPO", "FUTURE_FLAG"]', 1) == [
        FLAG_REPS_TYPO,
        "FUTURE_FLAG",
    ]
    assert rust_export._history_flags("", 1) == []
    assert rust_export._history_flags(None, 1) == []
    with pytest.raises(ValueError, match="not a stored JSON list"):
        rust_export._history_flags("REPS_TYPO", 1)


def test_history_frame_reuses_the_loaded_clean_sets() -> None:
    """The frame path and the SQL path produce the same history document."""
    store = _synthetic_store()
    training = make_training([
        {"Date": "2026-10-28", "Exercise": "Safety Squat Bar",
         "Weight_Used": "100", "RIR": "2", "Reps_Done": "5",
         "Avg_velocity": "0.400000"},
        {"Date": "2026-10-30", "Exercise": "Safety Squat Bar",
         "Weight_Used": "105", "RIR": "2", "Reps_Done": "5"},
        {"Date": "2026-10-30", "Exercise": "Competition Bench Press",
         "Weight_Used": "80", "RIR": "2", "Reps_Done": "5"},
    ])
    importer.import_export(
        store.connection, training,
        training_sha256=importer.sha256_frame(training),
    )
    try:
        history = History.load(store.connection, end=FOR_DATE)
        baseline = exporter.build_document(
            store.connection, for_date=FOR_DATE, session_type="squat",
        )
        reused = exporter.build_document(
            store.connection, for_date=FOR_DATE, session_type="squat",
            history_frame=history.sets,
        )
    finally:
        store.close()
    assert reused == baseline

"""Step 2 generator core: deterministic selection, eligibility and availability."""

from __future__ import annotations

import json

import pandas as pd
import pytest

from strength_coach import settings_registry
from strength_coach.features import dwell
from strength_coach.prescribe import generator, resolver_policy, templates
from strength_coach.prescribe.resolver_settings import ResolverSettings
from strength_coach.prescribe.store_view import StoreView
from strength_coach.rules import RuleContext, loader
from strength_coach.store import db, repositories
from strength_coach.utils import exercises


def _view(conn, for_date):
    """The read seam the generator reads through."""
    return StoreView.from_connection(conn, for_date)


def _settings(**overrides) -> ResolverSettings:
    values = dict(settings_registry.snapshot().values)
    values.update(overrides)
    return ResolverSettings.from_values(values)


def _strict(**overrides) -> ResolverSettings:
    """Settings that require an explicit can_do, for tests of rated selection."""
    values = {"resolver.eligibility.auto_requires_can_do": True}
    values.update(overrides)
    return _settings(**values)


def _rate(
    conn,
    exercise_id: str,
    *,
    can_do: bool = True,
    will_do: bool = True,
    feels_bad: bool = False,
    rated_on: str = "2026-10-30",
) -> None:
    repositories.append_exercise_suitability(
        conn,
        exercise_id=exercise_id,
        rated_on=rated_on,
        can_do=can_do,
        will_do=will_do,
        feels_bad=feels_bad,
    )


def _rate_defaults(conn, session_type: str, *, skip: tuple[str, ...] = ()) -> None:
    template = templates.SessionTemplate.load(session_type)
    seen: set[str] = set()
    for slot in template.slots:
        exercise_id = slot.default_exercise
        if exercise_id in skip or exercise_id in seen:
            continue
        _rate(conn, exercise_id)
        seen.add(exercise_id)


def _history(
    conn,
    session_type: str,
    exercise_id: str,
    order_index: int = 1,
    *,
    for_date: str = "2026-10-30",
) -> None:
    plan = {"items": [{"order_index": order_index, "exercise_id": exercise_id}]}
    conn.execute(
        """
        INSERT INTO workout_session
            (workout_id, for_date, session_type, status, plan_json, readiness_json,
             started_at, ended_at)
        VALUES (?, ?, ?, 'completed', ?, '{}', ?, ?)
        """,
        (
            f"w-{session_type}-{exercise_id}",
            for_date,
            session_type,
            json.dumps(plan),
            f"{for_date}T10:00:00Z",
            f"{for_date}T11:00:00Z",
        ),
    )


def _raw_workout(
    conn,
    session_type: str,
    plan_json: str,
    *,
    for_date: str,
    suffix: str,
) -> None:
    conn.execute(
        """
        INSERT INTO workout_session
            (workout_id, for_date, session_type, status, plan_json, readiness_json,
             started_at, ended_at)
        VALUES (?, ?, ?, 'completed', ?, '{}', ?, ?)
        """,
        (
            f"w-{suffix}",
            for_date,
            session_type,
            plan_json,
            f"{for_date}T10:00:00Z",
            f"{for_date}T11:00:00Z",
        ),
    )


def _prescription(
    conn,
    prescription_id: str,
    exercise_id: str,
    *,
    for_date: str,
    order_index: int = 1,
) -> None:
    run = repositories.start_run(conn, input_hash=prescription_id, code_version="test")
    repositories.append_prescription(
        conn,
        prescription_id=prescription_id,
        run_id=run.run_id,
        for_date=for_date,
        session_type="squat",
        fallback_level="full",
        rule_document_version="test",
        calibration_ids=(),
        approved_by="deterministic",
        items=[
            {
                "order_index": order_index,
                "exercise_id": exercise_id,
                "sets": 3,
                "reps_low": 5,
                "reps_high": 5,
                "load_kg": 100.0,
                "load_basis": "absolute",
                "rounding_increment": 2.5,
                "rir_target": 2,
                "essential": True,
            }
        ],
    )


def test_require_can_do_false_allows_unrated_selection() -> None:
    store = db.Store(":memory:")
    try:
        session = generator.generate(
            store.connection,
            for_date="2026-11-01",
            session_type="squat",
            settings=_settings(
                **{"resolver.eligibility.auto_requires_can_do": False}
            ),
        )
        assert session.exercise_ids
        # With can_do not required, an unrated selection is startable, not pending.
        assert session.pending_ratings == ()
    finally:
        store.close()


def test_generates_the_blueprint_defaults_when_defaults_are_rated() -> None:
    store = db.Store(":memory:")
    try:
        _rate_defaults(store.connection, "squat")
        session = generator.generate(
            store.connection, for_date="2026-11-01", session_type="squat",
            settings=_strict(),
        )
        template = templates.SessionTemplate.load("squat")
        grouped = {alt for _g, alts in template.choose_one for alt in alts}
        assert session.exercise_ids[:6] == tuple(
            slot.default_exercise for slot in template.slots if slot.id not in grouped
        )
        chosen = [slot.slot_id for slot in session.slots]
        for _group, alternatives in template.choose_one:
            assert len([slot for slot in chosen if slot in alternatives]) == 1
        assert session.template.primary_exercise == "ssb_squat"
        assert session.pending_ratings == ()
        assert len(session.policy_digest) == 64
        assert len(session.catalogue_digest) == 64
    finally:
        store.close()


@pytest.mark.parametrize("session_type", templates.SESSION_TYPES)
def test_every_session_type_generates(session_type: str) -> None:
    store = db.Store(":memory:")
    try:
        _rate_defaults(store.connection, session_type)
        session = generator.generate(
            store.connection, for_date="2026-11-01", session_type=session_type,
            settings=_strict(),
        )
        assert session.session_type == session_type
        assert session.template.primary_exercise == templates.SessionTemplate.load(
            session_type
        ).primary_exercise
        assert len(session.slots) == len(session.template.slots)
    finally:
        store.close()


def test_unrated_power_slot_is_suggested_when_can_do_is_required() -> None:
    store = db.Store(":memory:")
    try:
        session = generator.generate(
            store.connection, for_date="2026-11-01", session_type="squat",
            settings=_settings(**{"resolver.eligibility.auto_requires_can_do": True}),
        )
        assert "box_jump" in session.exercise_ids
        assert "box_jump" in session.pending_ratings
    finally:
        store.close()


def test_power_slot_is_safety_checked_across_the_collection() -> None:
    store = db.Store(":memory:")
    try:
        _rate_defaults(store.connection, "squat")
        repositories.append_athlete_constraint(
            store.connection,
            kind="injury",
            region="knee",
            severity="hard_exclude",
            forbidden_exercises=("box_jump",),
        )
        session = generator.generate(
            store.connection, for_date="2026-11-01", session_type="squat"
        )
        power = next(slot for slot in session.slots if slot.slot_id == "power")
        assert power.exercise_id != "box_jump"
        assert power.exercise_id in {
            "broad_jump", "depth_jumps", "jump_squats",
        }
    finally:
        store.close()


def test_can_do_replaces_a_vetoed_default() -> None:
    store = db.Store(":memory:")
    try:
        _rate_defaults(store.connection, "squat")
        _rate(store.connection, "ssb_squat", can_do=False, rated_on="2026-10-31")
        _rate(store.connection, "competition_squat")
        session = generator.generate(
            store.connection, for_date="2026-11-01", session_type="squat",
            settings=_strict(),
        )
        assert session.template.primary_exercise == "competition_squat"
        main = next(slot for slot in session.slots if slot.slot_id == "squat_main")
        assert main.exercise_id == "competition_squat"
    finally:
        store.close()


def test_unrated_main_alternative_is_suggested_for_rating() -> None:
    store = db.Store(":memory:")
    try:
        _rate_defaults(store.connection, "squat")
        _rate(store.connection, "ssb_squat", can_do=False, rated_on="2026-10-31")
        session = generator.generate(
            store.connection, for_date="2026-11-01", session_type="squat",
            settings=_settings(**{"resolver.eligibility.auto_requires_can_do": True}),
        )
        assert session.template.primary_exercise != "ssb_squat"
        assert session.template.primary_exercise in session.pending_ratings
    finally:
        store.close()


def test_dwell_factor_keeps_the_lift_and_rotation_changes_it() -> None:
    store = db.Store(":memory:")
    try:
        _rate_defaults(store.connection, "squat")
        _rate(store.connection, "competition_squat")
        _history(store.connection, "squat", "ssb_squat")
        dwell.set_count(store.connection, "ssb_squat", 2)
        kept = generator.generate(
            store.connection,
            for_date="2026-11-01",
            session_type="squat",
            settings=_strict(**{"resolver.dwell.probability": 0.0}),
        )
        rotated = generator.generate(
            store.connection,
            for_date="2026-11-01",
            session_type="squat",
            settings=_strict(**{"resolver.dwell.probability": 1.0}),
        )
        assert kept.template.primary_exercise == "ssb_squat"
        assert rotated.template.primary_exercise == "competition_squat"
        kept_main = next(slot for slot in kept.slots if slot.slot_id == "squat_main")
        assert any("dwell" in reason for reason in kept_main.reasons)
        assert any("injury" in reason for reason in kept_main.reasons)
    finally:
        store.close()


def test_candidate_pools_seeded_draw_and_last_choice_fold() -> None:
    store = db.Store(":memory:")
    try:
        _rate_defaults(store.connection, "squat")
        _rate(store.connection, "competition_squat")
        _history(store.connection, "squat", "ssb_squat")
        dwell.set_count(store.connection, "ssb_squat", 2)
        kept = generator.candidate_pools(
            store.connection,
            for_date="2026-11-01",
            session_type="squat",
            settings=_settings(**{"resolver.dwell.probability": 0.0}),
        )
        demoted = generator.candidate_pools(
            store.connection,
            for_date="2026-11-01",
            session_type="squat",
            settings=_settings(**{"resolver.dwell.probability": 1.0}),
        )
        assert kept.pools["squat_main"][0] == "ssb_squat"
        assert demoted.pools["squat_main"][0] != "ssb_squat"
        assert "ssb_squat" in demoted.pools["squat_main"]
        assert demoted.pools["squat_main"].count("ssb_squat") == 1
    finally:
        store.close()


def test_dwell_variants_show_cap_draw_and_factor_order() -> None:
    base = ["ssb_squat", "competition_squat"]
    patterns = {"ssb_squat": "squat", "competition_squat": "squat"}
    counts = {"ssb_squat": 0, "competition_squat": 2}
    common = dict(
        seed=42,
        slot_id="squat_main",
        patterns=patterns,
        counts=counts,
        last_used={"ssb_squat": "2026-10-30"},
    )
    cap = generator._dwell_ordered_pool(
        base, settings=_settings(**{"resolver.dwell.probability": 1.0}),
        variant="cap", **common,
    )
    drawn = generator._dwell_ordered_pool(
        base, settings=_settings(**{"resolver.dwell.probability": 1.0}),
        variant="cap_draw", **common,
    )
    full = generator._dwell_ordered_pool(
        base, settings=_settings(**{"resolver.dwell.probability": 0.0}),
        variant="full", **common,
    )
    pure = generator._dwell_ordered_pool(
        base, settings=_settings(**{"resolver.dwell.probability": 0.0}),
        variant="pure_factor", **common,
    )
    assert cap == sorted(base)  # canonical, never input order
    # Known-history ssb_squat precedes never-done competition_squat in
    # both seeded variants; only the rejected pure-factor order puts
    # the higher-count fresh lift first.
    assert drawn[0] == "ssb_squat"
    assert full[0] == "ssb_squat"
    assert pure[0] == "competition_squat"
    assert pure[-1] == "ssb_squat"


def test_candidate_pools_keep_the_pool_when_every_candidate_is_at_the_cap() -> None:
    store = db.Store(":memory:")
    try:
        _rate_defaults(store.connection, "squat")
        _rate(store.connection, "competition_squat")
        for exercise_id in ("ssb_squat", "competition_squat"):
            dwell.set_count(store.connection, exercise_id, 7)
        pools = generator.candidate_pools(
            store.connection, for_date="2026-11-01", session_type="squat",
            settings=_strict(),
        )
        assert "ssb_squat" in pools.pools["squat_main"]
        assert "competition_squat" in pools.pools["squat_main"]
    finally:
        store.close()


def test_rotation_draw_is_reported_in_the_reasons() -> None:
    store = db.Store(":memory:")
    try:
        _rate_defaults(store.connection, "squat")
        _rate(store.connection, "competition_squat")
        _history(store.connection, "squat", "ssb_squat")
        session = generator.generate(
            store.connection,
            for_date="2026-11-01",
            session_type="squat",
            settings=_strict(**{"resolver.dwell.probability": 1.0}),
        )
        assert session.template.primary_exercise == "competition_squat"
        main = next(slot for slot in session.slots if slot.slot_id == "squat_main")
        assert any("rotation draw" in reason for reason in main.reasons)
    finally:
        store.close()


def test_hinge_main_pool_includes_sumo() -> None:
    store = db.Store(":memory:")
    try:
        _rate_defaults(store.connection, "hinge")
        _rate(store.connection, "sumo_deadlift")
        _history(store.connection, "hinge", "trap_bar_deadlift")
        session = generator.generate(
            store.connection,
            for_date="2026-11-01",
            session_type="hinge",
            settings=_strict(**{"resolver.dwell.probability": 1.0}),
        )
        assert session.template.primary_exercise == "sumo_deadlift"
    finally:
        store.close()


def test_hinge_main_pool_can_choose_the_conventional_deadlift() -> None:
    store = db.Store(":memory:")
    try:
        _rate_defaults(store.connection, "hinge")
        # Make the two original hinges unavailable, then rate the newly pooled conventional
        # pull (DEC-RESOLVER-39).
        _rate(
            store.connection, "trap_bar_deadlift", can_do=False, rated_on="2026-10-31"
        )
        _rate(store.connection, "sumo_deadlift", can_do=False, rated_on="2026-10-31")
        _rate(store.connection, "conventional_deadlift", rated_on="2026-10-31")
        session = generator.generate(
            store.connection,
            for_date="2026-11-01",
            session_type="hinge",
            settings=_strict(**{"resolver.dwell.probability": 1.0}),
        )
        assert session.template.primary_exercise == "conventional_deadlift"
    finally:
        store.close()


def test_bench_hinge_support_collection_includes_the_trap_bar() -> None:
    collections = resolver_policy.load_collections()
    assert set(collections.by_name["hinge_support"].members) == {
        "trap_bar_deadlift",
        "sumo_deadlift",
    }


def test_bench_hinge_support_can_choose_the_trap_bar() -> None:
    store = db.Store(":memory:")
    try:
        _rate_defaults(store.connection, "bench_hinge")
        _rate(store.connection, "trap_bar_deadlift")
        # The sumo stays the default, but it is no longer the only support lift (DEC-SPINE-09).
        _rate(
            store.connection, "sumo_deadlift", can_do=False, rated_on="2026-10-31"
        )
        session = generator.generate(
            store.connection,
            for_date="2026-11-01",
            session_type="bench_hinge",
            settings=_settings(**{"resolver.dwell.probability": 1.0}),
        )
        support = next(
            slot for slot in session.slots if slot.slot_id == "hinge_support"
        )
        assert support.exercise_id == "trap_bar_deadlift"
    finally:
        store.close()


def test_pattern_flexibility_can_change_a_core_slot() -> None:
    """choose_one: with other core alternatives unrated, core_stability is chosen."""
    store = db.Store(":memory:")
    try:
        _rate_defaults(
            store.connection, "squat",
            skip=("ab_wheel", "plank", "hanging_leg_raise", "bird_dog",
                  "flat_bench_sit_ups", "carry"),
        )
        _rate(store.connection, "pallof_press")
        for blocked in ("ab_wheel", "plank", "hanging_leg_raise", "bird_dog",
                        "flat_bench_sit_ups", "carry", "side_plank",
                        "high_to_low_cable_chop", "incline_sit_ups"):
            _rate(store.connection, blocked, will_do=False)
        session = generator.generate(
            store.connection,
            for_date="2026-11-01",
            session_type="squat",
            settings=_strict(),
        )
        core = [
            slot for slot in session.slots
            if slot.slot_id.startswith("core_")
        ]
        assert len(core) == 1
        assert core[0].exercise_id == "pallof_press"
        assert core[0].pattern == "core_stability"
        assert session.template.choose_one == ()
    finally:
        store.close()


def test_required_pattern_repair_uses_the_first_member_as_dwell_fallback() -> None:
    """Repair fallback: the first canonical member is the only non-dwell candidate.

    Membership is the permission now (issue #113), so the old slot_pools
    scenario -- a row exercise permitted in the pull-up slot -- cannot be
    expressed; the fallback rule itself is exercised directly against a
    collection whose members span two patterns.
    """
    template = templates.SessionTemplate.load("hinge")
    slot = next(s for s in template.slots if s.id == "accessory_arms")
    taxonomy = exercises.taxonomy().entities
    suitability = {
        exercise_id: {"can_do": True, "will_do": True, "feels_bad": False}
        for exercise_id in slot.members
    }
    candidates = generator._repair_candidates(
        slot,
        slot.members,
        {"elbow_flexion", "triceps_extension"},
        set(),
        set(),
        suitability,
        _strict(),
        taxonomy,
        # Every elbow-flexion member is at the dwell cap, so dwell
            # exclusion leaves only triceps candidates; the first canonical
            # member (an elbow-flexion member) is the documented fallback.
        {exercise_id: 7 for exercise_id in slot.members
         if taxonomy[exercise_id].get("pattern") == "elbow_flexion"},
        {"elbow_flexion"},
    )
    assert candidates == [slot.members[0]]


def test_generated_hinge_session_covers_required_patterns_from_collections() -> None:
    store = db.Store(":memory:")
    try:
        _rate_defaults(store.connection, "hinge")
        session = generator.generate(
            store.connection,
            for_date="2026-11-01",
            session_type="hinge",
            settings=_strict(),
        )
        by_slot = {slot.slot_id: slot.exercise_id for slot in session.slots}
        assert by_slot["accessory_pull_up"] == "pull_up"
        assert by_slot["accessory_row"] == "dumbbell_row"
    finally:
        store.close()


def test_will_do_and_feels_bad_are_suggestion_only() -> None:
    store = db.Store(":memory:")
    try:
        _rate_defaults(store.connection, "squat")
        _rate(store.connection, "front_squat", will_do=False)
        session = generator.generate(
            store.connection, for_date="2026-11-01", session_type="squat",
            settings=_strict(),
        )
        assert session.template.primary_exercise == "ssb_squat"
        assert "front_squat" in session.suggestions
    finally:
        store.close()


def test_unrated_confirm_surfaces_suggestions_but_does_not_select_them() -> None:
    store = db.Store(":memory:")
    try:
        _rate_defaults(store.connection, "squat")
        session = generator.generate(
            store.connection, for_date="2026-11-01", session_type="squat",
            settings=_strict(),
        )
        assert "front_squat" in session.suggestions
        assert "front_squat" not in session.exercise_ids
    finally:
        store.close()


def test_unrated_exclude_hides_candidates() -> None:
    store = db.Store(":memory:")
    try:
        _rate_defaults(store.connection, "squat")
        session = generator.generate(
            store.connection,
            for_date="2026-11-01",
            session_type="squat",
            settings=_settings(**{"resolver.eligibility.unrated_mode": "exclude"}),
        )
        assert "front_squat" not in session.suggestions
    finally:
        store.close()


def test_pending_rating_rule_is_consistent_when_unrated_is_allowed() -> None:
    store = db.Store(":memory:")
    try:
        session = generator.generate(
            store.connection,
            for_date="2026-11-01",
            session_type="squat",
            settings=_settings(
                **{
                    "resolver.eligibility.auto_requires_can_do": False,
                    "resolver.eligibility.unrated_mode": "exclude",
                }
            ),
        )
        assert session.pending_ratings == ()
        assert all(not slot.pending_rating for slot in session.slots)
    finally:
        store.close()


def test_availability_checks_main_and_secondary() -> None:
    from strength_coach import settings_profile

    store = db.Store(":memory:")
    try:
        settings_profile.save(
            store.connection,
            set_values={"resolver.eligibility.auto_requires_can_do": False},
            effective_from="2026-10-01",
        )
        repositories.append_athlete_constraint(
            store.connection,
            kind="injury",
            region="knee",
            severity="hard_exclude",
            forbidden_patterns=("squat",),
        )
        availability = generator.available_session_types(
            store.connection, "2026-11-01"
        )
        assert availability["squat"] is False
        assert availability["bench_squat"] is False
        assert availability["hinge"] is True
        assert availability["bench_hinge"] is True
    finally:
        store.close()


def test_history_merges_workout_and_prescription_by_date() -> None:
    store = db.Store(":memory:")
    try:
        _history(store.connection, "squat", "ssb_squat")
        _prescription(
            store.connection,
            "p-same-date",
            "front_squat",
            for_date="2026-10-30",
        )
        _prescription(
            store.connection,
            "p-older",
            "competition_squat",
            for_date="2026-10-29",
        )
        history = _view(store.connection, "2026-11-01").choice_history("squat", "2026-11-01")
        assert history[0][1] == "ssb_squat"
        assert history[1][1] == "competition_squat"
        assert all(entry.get(1) != "front_squat" for entry in history)
        assert generator._last_choice(history, 1) == ("ssb_squat", 1)
        assert generator._last_choice([{0: "x"}, {1: "y"}], 1) == ("y", 1)
        assert generator._last_choice([{0: "x"}], 1) == (None, 0)
    finally:
        store.close()


def test_completed_workout_with_empty_mapping_blocks_prescription() -> None:
    store = db.Store(":memory:")
    try:
        _raw_workout(
            store.connection,
            "squat",
            '{"items": []}',
            for_date="2026-10-30",
            suffix="empty",
        )
        _prescription(
            store.connection,
            "p-empty",
            "front_squat",
            for_date="2026-10-30",
        )
        assert _view(store.connection, "2026-11-01").choice_history("squat", "2026-11-01") == []
    finally:
        store.close()


def test_completed_workout_with_malformed_mapping_blocks_prescription() -> None:
    store = db.Store(":memory:")
    try:
        _raw_workout(
            store.connection,
            "squat",
            "not-json",
            for_date="2026-10-30",
            suffix="malformed",
        )
        _prescription(
            store.connection,
            "p-malformed",
            "front_squat",
            for_date="2026-10-30",
        )
        assert _view(store.connection, "2026-11-01").choice_history("squat", "2026-11-01") == []
    finally:
        store.close()


def test_prescription_is_used_only_without_a_completed_workout() -> None:
    store = db.Store(":memory:")
    try:
        _prescription(
            store.connection,
            "p-used",
            "front_squat",
            for_date="2026-10-29",
        )
        history = _view(store.connection, "2026-11-01").choice_history("squat", "2026-11-01")
        assert history[0][1] == "front_squat"
    finally:
        store.close()


def test_multiple_prescriptions_on_one_date_are_deterministic() -> None:
    store = db.Store(":memory:")
    try:
        _prescription(
            store.connection, "p-a", "front_squat", for_date="2026-10-29"
        )
        _prescription(
            store.connection, "p-b", "competition_squat", for_date="2026-10-29"
        )
        history = _view(store.connection, "2026-11-01").choice_history("squat", "2026-11-01")
        assert history[0][1] == "competition_squat"
        assert all(entry.get(1) != "front_squat" for entry in history)
    finally:
        store.close()


def test_collections_digest_tracks_validated_content() -> None:
    from strength_coach.utils import exercise_collections

    def digest(patterns):
        document = {"schema_version": "2.0.0", "collections": {
            "main": {"role": "primary", "patterns": list(patterns)},
        }}
        parsed = exercise_collections.parse_collections(
            document, entities=exercises.taxonomy().entities,
        )
        return resolver_policy.collections_digest(parsed)

    assert digest(("squat",)) == digest(("squat",))
    # A different pattern set derives different membership, so the digest moves.
    assert digest(("squat",)) != digest(("hinge",))


def test_dwell_defaults_are_resolved_from_the_registry() -> None:
    settings = _settings()
    assert settings.dwell_target == 7
    assert settings.dwell_tau == pytest.approx(0.5)
    assert settings.dwell_probability == pytest.approx(0.1)


def test_pattern_level_injury_exclusions_match_candidates() -> None:
    taxonomy = exercises.taxonomy().entities
    assert generator._injury_excludes(
        "box_jump", {"pattern:power_jump"}, taxonomy
    )
    assert not generator._injury_excludes(
        "box_jump", {"pattern:squat"}, taxonomy
    )
    auto, suggestions, _reasons = generator._classify_candidates(
        ["box_jump"],
        {"power_jump"},
        set(),
        {"pattern:power_jump"},
        {},
        _settings(),
        taxonomy,
    )
    assert auto == []
    assert suggestions == []


def test_injury_score_is_candidate_specific_for_low_back() -> None:
    from types import SimpleNamespace

    region = SimpleNamespace(
        status="review",
        linked_exercises=("pattern:squat",),
        region="low_back",
    )
    injury = SimpleNamespace(region=lambda name: region if name == "low_back" else None)
    taxonomy = exercises.taxonomy().entities
    assert generator._injury_component(injury, "ssb_squat", taxonomy) < 1.0
    assert generator._injury_component(injury, "bench_press", taxonomy) == 1.0


def test_provisional_spinal_cost_respects_the_authoritative_override() -> None:
    rule = loader.load_document().rule("PRG-SPINE-001")
    entities = exercises.taxonomy().entities
    low = RuleContext(
        sets=pd.DataFrame(),
        sessions=pd.DataFrame(),
        entities=entities,
        spinal_costs={"competition_squat": 1.0},
    )
    high = RuleContext(
        sets=pd.DataFrame(),
        sessions=pd.DataFrame(),
        entities=entities,
        spinal_costs={"competition_squat": 9.0},
    )
    template = templates.SessionTemplate.load("squat")
    main = next(slot for slot in template.slots if slot.id == "squat_main")
    low_delta = generator._provisional_spinal_delta(
        rule, low, "2026-10-26", template, {}, main, "competition_squat", 0.0
    )
    high_delta = generator._provisional_spinal_delta(
        rule, high, "2026-10-26", template, {}, main, "competition_squat", 0.0
    )
    assert low_delta > 0
    assert high_delta > low_delta


def test_provisional_spinal_cost_includes_earlier_selections() -> None:
    rule = loader.load_document().rule("PRG-SPINE-001")
    entities = exercises.taxonomy().entities
    context = RuleContext(
        sets=pd.DataFrame(),
        sessions=pd.DataFrame(),
        entities=entities,
        spinal_costs={"competition_squat": 9.0},
    )
    template = templates.SessionTemplate.load("squat")
    erector = next(slot for slot in template.slots if slot.id == "erector")
    without = generator._provisional_spinal_delta(
        rule, context, "2026-10-26", template, {}, erector, "back_extension", 0.0
    )
    with_earlier = generator._provisional_spinal_delta(
        rule,
        context,
        "2026-10-26",
        template,
        {"squat_main": "competition_squat"},
        erector,
        "back_extension",
        0.0,
    )
    assert with_earlier > without


def test_final_spinal_validation_aggregates_duplicate_exercise_sets() -> None:
    rule = loader.load_document().rule("PRG-SPINE-001")
    entities = exercises.taxonomy().entities
    context = RuleContext(
        sets=pd.DataFrame(),
        sessions=pd.DataFrame(),
        entities=entities,
        spinal_costs={"back_extension": 2.0},
    )
    template = templates.SessionTemplate.load("squat")
    one = {"erector": "back_extension"}
    two = {"erector": "back_extension", "core_anti_extension": "back_extension"}
    erector = next(slot for slot in template.slots if slot.id == "erector")
    core = next(slot for slot in template.slots if slot.id == "core_anti_extension")
    one_extra = generator._session_spinal_extra(
        template, one, erector, "back_extension", "2026-10-26"
    )
    two_extra = generator._session_spinal_extra(
        template, two, erector, "back_extension", "2026-10-26"
    )
    one_back = [row for row in one_extra if row[1] == "back_extension"]
    two_back = [row for row in two_extra if row[1] == "back_extension"]
    assert len(one_back) == 1
    assert len(two_back) == 1
    assert two_back[0][3] > one_back[0][3]
    final_one = [("generator", "back_extension", "2026-10-26", erector.sets, None)]
    final_two = [
        ("generator", "back_extension", "2026-10-26", erector.sets + core.sets, None)
    ]
    one_cost = generator._weekly_spinal_cost(rule, context, "2026-10-26", final_one)
    two_cost = generator._weekly_spinal_cost(rule, context, "2026-10-26", final_two)
    assert two_cost > one_cost
    cap = (one_cost + two_cost) / 2
    generator._validate_spinal(
        rule, context, template, one, "2026-10-26", cap, "squat"
    )
    with pytest.raises(generator.GenerationError, match="exceeds cap"):
        generator._validate_spinal(
            rule, context, template, two, "2026-10-26", cap, "squat"
        )


def test_candidate_pools_returns_eligible_ordered_slots() -> None:
    store = db.Store(":memory:")
    try:
        pools = generator.candidate_pools(
            store.connection,
            for_date="2026-11-01",
            session_type="squat",
            settings=_settings(
                **{"resolver.eligibility.auto_requires_can_do": False}
            ),
        )
    finally:
        store.close()
    assert set(pools.pools) == {slot.id for slot in pools.template.slots}
    assert all(pools.pools[slot.id] for slot in pools.template.slots)
    assert pools.policy_digest
    assert pools.catalogue_digest
    assert pools.main_slot is not None


def _auto_store():
    from strength_coach import settings_profile

    store = db.Store(":memory:")
    settings_profile.save(
        store.connection,
        set_values={"resolver.eligibility.auto_requires_can_do": False},
        effective_from="2026-10-01",
    )
    return store


def _main_pool(conn):
    settings = _settings(
        **{"resolver.eligibility.auto_requires_can_do": False}
    )
    pools = generator.candidate_pools(
        conn, for_date="2026-11-01", session_type="squat", settings=settings
    )
    return pools, list(pools.pools["squat_main"])


def test_all_suggestion_only_main_candidates_make_squat_unavailable() -> None:
    store = _auto_store()
    try:
        _pools, main_ids = _main_pool(store.connection)
        for exercise_id in main_ids:
            _rate(store.connection, exercise_id, will_do=False)
        with pytest.raises(generator.GenerationError):
            generator.candidate_pools(
                store.connection,
                for_date="2026-11-01",
                session_type="squat",
                settings=_settings(
                    **{"resolver.eligibility.auto_requires_can_do": False}
                ),
            )
        assert generator.available_session_types(
            store.connection, "2026-11-01"
        )["squat"] is False
    finally:
        store.close()


def test_feels_bad_candidates_are_suggestion_only() -> None:
    store = _auto_store()
    try:
        _pools, main_ids = _main_pool(store.connection)
        for exercise_id in main_ids:
            _rate(store.connection, exercise_id, feels_bad=True)
        with pytest.raises(generator.GenerationError):
            generator.candidate_pools(
                store.connection,
                for_date="2026-11-01",
                session_type="squat",
                settings=_settings(
                    **{"resolver.eligibility.auto_requires_can_do": False}
                ),
            )
        assert generator.available_session_types(
            store.connection, "2026-11-01"
        )["squat"] is False
    finally:
        store.close()


def test_hard_constraint_makes_candidate_pools_and_scheduler_agree() -> None:
    store = _auto_store()
    try:
        repositories.append_athlete_constraint(
            store.connection,
            kind="injury",
            region="knee",
            severity="hard_exclude",
            forbidden_patterns=("squat",),
        )
        with pytest.raises(generator.GenerationError):
            generator.candidate_pools(
                store.connection,
                for_date="2026-11-01",
                session_type="squat",
                settings=_settings(
                    **{"resolver.eligibility.auto_requires_can_do": False}
                ),
            )
        assert generator.available_session_types(
            store.connection, "2026-11-01"
        )["squat"] is False
    finally:
        store.close()


def test_active_injury_excludes_only_the_linked_pattern() -> None:
    taxonomy = exercises.taxonomy().entities
    auto, suggestions, _reasons = generator._classify_candidates(
        ["ssb_squat", "bench_press"],
        {"squat", "horizontal_push"},
        set(),
        {"pattern:squat"},
        {},
        _settings(**{"resolver.eligibility.auto_requires_can_do": False}),
        taxonomy,
    )
    assert "ssb_squat" not in auto
    assert "bench_press" in auto
    assert suggestions == []


def test_valid_auto_candidate_survives_alongside_suggestions() -> None:
    store = _auto_store()
    try:
        _pools, main_ids = _main_pool(store.connection)
        _rate(store.connection, main_ids[0], will_do=True)
        for exercise_id in main_ids[1:]:
            _rate(store.connection, exercise_id, will_do=False)
        pools = generator.candidate_pools(
            store.connection,
            for_date="2026-11-01",
            session_type="squat",
            settings=_settings(
                **{"resolver.eligibility.auto_requires_can_do": False}
            ),
        )
        assert pools.pools["squat_main"] == (main_ids[0],)
        assert generator.available_session_types(
            store.connection, "2026-11-01"
        )["squat"] is True
    finally:
        store.close()


def test_required_patterns_must_fit_distinct_slots() -> None:
    assert generator._patterns_assignable(
        ("squat", "horizontal_pull"),
        {"main": {"squat"}, "row": {"horizontal_pull"}},
    )
    assert not generator._patterns_assignable(
        ("squat", "horizontal_pull"),
        {"main": {"squat"}, "row": {"squat"}},
    )
    assert not generator._patterns_assignable(
        ("squat",),
        {"main": {"horizontal_pull"}, "row": {"horizontal_pull"}},
    )
    # The union contains every required pattern, but no distinct-slot assignment exists.
    assert not generator._patterns_assignable(
        ("x", "y", "z"),
        {"a": {"x", "y"}, "b": {"x", "z"}},
    )


def test_effective_required_patterns_drop_a_conflicting_later_requirement() -> None:
    from dataclasses import replace
    from types import MappingProxyType

    from strength_coach.utils import pattern_registry

    policy = resolver_policy.ResolverPolicy.load()
    required = dict(policy.required_patterns)
    required["squat"] = ("squat", "horizontal_pull", "hinge_ballistic")
    policy = replace(policy, required_patterns=MappingProxyType(required))
    slot_defaults = {
        "sets": 3,
        "reps_low": 5,
        "reps_high": 8,
        "rir_low": 2,
        "rir_high": 3,
        "rest_s": 120,
        "essential": False,
        "load_source": "e1rm",
    }
    template = templates.SessionTemplate(
        session_type="squat",
        label="test",
        slots=(
            templates.Slot(
                id="main", role="primary",
                members=("ssb_squat",), **{**slot_defaults, "essential": True},
            ),
            templates.Slot(id="opt_a", members=("dumbbell_row",), **slot_defaults),
            templates.Slot(id="opt_b", members=("kettlebell_swing",), **slot_defaults),
        ),
        schema_version="2.0.0",
        choose_one=(("optional", ("opt_a", "opt_b")),),
    )
    taxonomy = exercises.taxonomy().entities
    registry = pattern_registry.PatternRegistry.load()
    pools = {
        "main": ("ssb_squat",),
        "opt_a": ("dumbbell_row",),
        "opt_b": ("kettlebell_swing",),
    }
    patterns_by_slot = {
        "main": {"squat"},
        "choose_one:optional": {"horizontal_pull", "hinge"},
    }
    required_keys, relaxed = generator._effective_required_patterns(
        template, policy, pools, patterns_by_slot, taxonomy, registry,
    )
    assert required_keys == ("squat", "horizontal_pull")
    assert relaxed == ("hinge_ballistic",)


def test_scheduler_required_patterns_use_slot_matching() -> None:
    from dataclasses import replace
    from types import MappingProxyType

    store = _auto_store()
    try:
        policy = resolver_policy.ResolverPolicy.load()
        required = dict(policy.required_patterns)
        required["squat"] = (*required["squat"], "impossible_pattern")
        bad_policy = replace(policy, required_patterns=MappingProxyType(required))
        assert generator.available_session_types(
            store.connection, "2026-11-01", policy=bad_policy
        )["squat"] is False
        with pytest.raises(generator.GenerationError):
            generator.candidate_pools(
                store.connection,
                for_date="2026-11-01",
                session_type="squat",
                policy=bad_policy,
                settings=_settings(
                    **{"resolver.eligibility.auto_requires_can_do": False}
                ),
            )
    finally:
        store.close()


def test_candidate_pools_are_deterministic_and_apply_the_dwell_cap() -> None:
    store = _auto_store()
    try:
        settings = _settings(
            **{"resolver.eligibility.auto_requires_can_do": False}
        )
        first = generator.candidate_pools(
            store.connection, for_date="2026-11-01", session_type="squat",
            settings=settings,
        )
        second = generator.candidate_pools(
            store.connection, for_date="2026-11-01", session_type="squat",
            settings=settings,
        )
        assert first.pools == second.pools
        retained = first.pools["squat_main"][0]
        dwell.set_count(store.connection, retained, settings.dwell_target)
        capped = generator.candidate_pools(
            store.connection, for_date="2026-11-01", session_type="squat",
            settings=settings,
        )
        assert retained not in capped.pools["squat_main"]
    finally:
        store.close()


def test_registry_dwell_defaults_are_shipped() -> None:
    snapshot = settings_registry.snapshot()
    assert snapshot.get("resolver.dwell.target") == 7
    assert snapshot.get("resolver.dwell.tau") == pytest.approx(0.5)
    assert snapshot.get("resolver.dwell.probability") == pytest.approx(0.1)
    assert "resolver.weights.dwell" not in snapshot.values


def test_choose_one_joint_choice_takes_the_highest_ranked_candidate() -> None:
    """Regression (issue #113 stage 2): `_rank` is best-first and a higher
    score is better (`_rank_key` sorts by `-score`), so the joint
    choose_one choice must take the alternative whose best candidate has
    the highest score, never the lowest. The suspected inverted
    comparison (`score_alt < best_score`) would pick `accessory_shoulder`
    here. Ties keep config order.
    """
    ranked = {
        "accessory_arms": (
            generator._Candidate("barbell_curl", "elbow_flexion", 0.9, ()),
            generator._Candidate("preacher_curl", "elbow_flexion", 0.4, ()),
        ),
        "accessory_shoulder": (
            generator._Candidate("lateral_raise", "shoulder_isolation", 0.5, ()),
        ),
    }
    slot_id, candidate = generator._best_choose_one_candidate(ranked)
    assert slot_id == "accessory_arms"
    assert candidate.exercise_id == "barbell_curl"
    tied = {
        "accessory_arms": (
            generator._Candidate("barbell_curl", "elbow_flexion", 0.5, ()),
        ),
        "accessory_shoulder": (
            generator._Candidate("lateral_raise", "shoulder_isolation", 0.5, ()),
        ),
    }
    assert generator._best_choose_one_candidate(tied)[0] == "accessory_arms"
    assert generator._best_choose_one_candidate({}) is None

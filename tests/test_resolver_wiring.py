"""Step 4C: resolver dispatch into the real prescription path."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from types import MappingProxyType, SimpleNamespace

import pytest
from conftest import make_training

from strength_coach import history, settings_profile, workout
from strength_coach.features import programme
from strength_coach.prescribe import (
    build_prescription,
    evaluator,
    generator,
    resolver,
    resolver_policy,
    templates,
)
from strength_coach.prescribe import (
    persistence as prescription_persistence,
)
from strength_coach.prescribe.evaluator import EvaluationInputs
from strength_coach.rules import History
from strength_coach.store import db, importer, repositories
from strength_coach.web import server

ROWS = [
    {"Date": "2024-01-01", "Exercise": "Safety Squat Bar", "Weight_Used": "100",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-01-08", "Exercise": "Safety Squat Bar", "Weight_Used": "100",
     "RIR": "2", "Reps_Done": "5"},
]

DROP_ROWS = [
    {"Date": "2026-10-26", "Exercise": "Trap Bar Deadlift", "Weight_Used": "150",
     "RIR": "2", "Reps_Done": "5"}
    for _ in range(10)
]


@contextmanager
def store():
    training = make_training(ROWS)
    instance = db.Store(":memory:")
    try:
        importer.import_export(
            instance.connection, training,
            training_sha256=importer.sha256_frame(training),
        )
        # These tests select their resolver mode explicitly; keep the default profile on the
        # fixed-template path so the historical flag-off assertions remain explicit.
        settings_profile.save(
            instance.connection,
            set_values={"resolver.enabled": False},
            effective_from="2000-01-01",
        )
        yield instance
    finally:
        instance.close()


@contextmanager
def drop_store():
    training = make_training(DROP_ROWS)
    instance = db.Store(":memory:")
    try:
        importer.import_export(
            instance.connection, training,
            training_sha256=importer.sha256_frame(training),
        )
        settings_profile.save(
            instance.connection,
            set_values={"resolver.enabled": False},
            effective_from="2000-01-01",
        )
        yield instance
    finally:
        instance.close()


def _pools(session_type: str = "squat"):
    base = templates.SessionTemplate.load(session_type)
    main_id = "squat_main" if session_type == "squat" else "hinge_main"
    slots = tuple(slot for slot in base.slots if slot.id in {"power", main_id})
    main_exercise = "ssb_squat" if session_type == "squat" else "trap_bar_deadlift"
    return generator.CandidatePools(
        template=base.pruned({slot.id for slot in slots}),
        pools={
            "power": ("box_jump",),
            main_id: (main_exercise,),
        },
        main_slot=next(slot for slot in slots if slot.id == main_id),
        policy_digest="p" * 64,
        catalogue_digest="c" * 64,
    )


def _without_required_patterns(monkeypatch):
    policy = resolver_policy.ResolverPolicy.load()
    empty = replace(
        policy,
        required_patterns=MappingProxyType(
            {session: () for session in templates.SESSION_TYPES}
        ),
    )
    monkeypatch.setattr(
        resolver_policy.ResolverPolicy,
        "load",
        classmethod(lambda cls, path=None: empty),
    )
    # The production path now prefers the policy injected in the build's config document, so
    # the permissive stub has to cover that entry point too.
    monkeypatch.setattr(
        resolver_policy.ResolverPolicy,
        "from_text",
        classmethod(lambda cls, body, **kwargs: empty),
    )
    return empty


@pytest.mark.python_paths
def test_enabled_resolver_dispatches_and_attaches_provenance(monkeypatch) -> None:
    _without_required_patterns(monkeypatch)
    with store() as instance:
        settings_profile.save(
            instance.connection,
            set_values={"resolver.enabled": True},
            resolver_enable_confirmed=True,
            effective_from="2024-01-01",
        )
        monkeypatch.setattr(
            resolver.generator, "candidate_pools", lambda *args, **kwargs: _pools()
        )
        prescription = build_prescription(
            instance.connection, for_date="2024-01-15", session_type="squat"
        )
    assert [item.exercise_id for item in prescription.items] == [
        "box_jump", "ssb_squat"
    ]
    metadata = prescription.notes["resolver"]
    assert metadata["assignment"]["squat_main"] == "ssb_squat"
    assert metadata["template_digest"]
    assert metadata["policy_digest"] == "p" * 64
    assert metadata["catalogue_digest"] == "c" * 64
    assert metadata["input_hash"]
    assert metadata["generated_session"]["assignment"]["squat_main"] == "ssb_squat"
    snapshot_slots = metadata["generated_session"]["slots"]
    squat_slot = next(slot for slot in snapshot_slots if slot["id"] == "squat_main")
    assert squat_slot["exercise_id"] == "ssb_squat"
    assert squat_slot["sets"] >= 1
    assert metadata["beam"]["best"]["feasible"] is True

    payload = server.prescription_dict(prescription)
    assert payload["generated_session"] == metadata["generated_session"]
    assert payload["policy_digest"] == "p" * 64
    assert payload["input_hash"] == metadata["input_hash"]
    with store() as instance:
        prescription_id = prescription_persistence.store_plan(instance.connection, payload)
        row = instance.connection.execute(
            "SELECT template_digest, policy_digest, input_hash, generated_session_json "
            "FROM prescription WHERE prescription_id = ?",
            (prescription_id,),
        ).fetchone()
    assert row["template_digest"] == metadata["template_digest"]
    assert row["policy_digest"] == metadata["policy_digest"]
    assert row["input_hash"] == metadata["input_hash"]
    assert row["generated_session_json"]


@pytest.mark.python_paths
def test_a_resolver_build_gathers_the_configuration_once(monkeypatch) -> None:
    """The build's configuration and resolved settings are shared by every candidate.

    Candidate evaluation re-enters `build_prescription` once per assignment. Without the
    injected document each entry would re-read the config directory and the profile, which is
    both the cost this boundary removes and a drift risk.
    """
    from strength_coach.prescribe import engine as engine_mod

    counts = {"gather": 0, "features": 0}
    real_gather = engine_mod.load_config_bundle
    real_features = settings_profile.feature_settings

    def counting_gather():
        counts["gather"] += 1
        return real_gather()

    def counting_features(conn, on_date, *, config=None):
        counts["features"] += 1
        return real_features(conn, on_date, config=config)

    _without_required_patterns(monkeypatch)
    with store() as instance:
        settings_profile.save(
            instance.connection,
            set_values={"resolver.enabled": True},
            resolver_enable_confirmed=True,
            effective_from="2024-01-01",
        )
        monkeypatch.setattr(engine_mod, "load_config_bundle", counting_gather)
        monkeypatch.setattr(settings_profile, "feature_settings", counting_features)
        monkeypatch.setattr(
            resolver.generator, "candidate_pools", lambda *args, **kwargs: _pools()
        )
        prescription = build_prescription(
            instance.connection, for_date="2024-01-15", session_type="squat"
        )
    assert prescription.executable, prescription.issues
    assert counts == {"gather": 1, "features": 1}


def test_cached_resolver_build_matches_uncached_serialization(monkeypatch) -> None:
    _without_required_patterns(monkeypatch)
    with store() as instance:
        settings_profile.save(
            instance.connection,
            set_values={"resolver.enabled": True},
            resolver_enable_confirmed=True,
            effective_from="2024-01-01",
        )
        monkeypatch.setattr(
            resolver.generator, "candidate_pools", lambda *args, **kwargs: _pools()
        )
        first = build_prescription(
            instance.connection, for_date="2024-01-15", session_type="squat"
        )
        second = build_prescription(
            instance.connection, for_date="2024-01-15", session_type="squat"
        )
    assert server.prescription_dict(first) == server.prescription_dict(second)


@pytest.mark.python_paths
def test_resolver_marks_unrated_suggestions_as_pending_and_blocks_start(monkeypatch) -> None:
    _without_required_patterns(monkeypatch)
    with store() as instance:
        settings_profile.save(
            instance.connection,
            set_values={
                "resolver.enabled": True,
                "resolver.eligibility.auto_requires_can_do": True,
            },
            resolver_enable_confirmed=True,
            effective_from="2024-01-01",
        )
        base = _pools()
        provisional = replace(
            base,
            suggestions={"power": ("box_jump",), "squat_main": ("ssb_squat",)},
        )
        monkeypatch.setattr(
            resolver.generator, "candidate_pools", lambda *args, **kwargs: provisional
        )
        prescription = build_prescription(
            instance.connection, for_date="2024-01-15", session_type="squat"
        )
        pending = prescription.notes["resolver"]["pending_ratings"]
        assert pending == ["box_jump", "ssb_squat"]
        payload = server.prescription_dict(prescription)
        with pytest.raises(ValueError, match="rate the suggested exercise"):
            workout.start(
                instance.connection, for_date="2024-01-15", plan=payload,
            )
        count = instance.connection.execute(
            "SELECT COUNT(*) FROM workout_session"
        ).fetchone()[0]
    assert count == 0


def test_unrated_suggestions_do_not_block_start_when_can_do_is_not_required(monkeypatch) -> None:
    _without_required_patterns(monkeypatch)
    with store() as instance:
        settings_profile.save(
            instance.connection,
            set_values={"resolver.enabled": True},
            resolver_enable_confirmed=True,
            effective_from="2024-01-01",
        )
        base = _pools()
        provisional = replace(
            base,
            suggestions={"power": ("box_jump",), "squat_main": ("ssb_squat",)},
        )
        monkeypatch.setattr(
            resolver.generator, "candidate_pools", lambda *args, **kwargs: provisional
        )
        prescription = build_prescription(
            instance.connection, for_date="2024-01-15", session_type="squat"
        )
        assert prescription.notes["resolver"]["pending_ratings"] == []
        payload = server.prescription_dict(prescription)
        started = workout.start(
            instance.connection, for_date="2024-01-15", plan=payload,
        )
    assert started["status"] == "in_progress"


@pytest.mark.python_paths
def test_level_one_back_flare_prefers_the_low_axial_squat() -> None:
    """A level-1 back flare keeps the squat family but penalises the axial choice."""
    with store() as instance:
        repositories.append_symptom(
            instance.connection,
            logged_on="2024-01-15",
            timing="pre_session",
            region="low_back",
            level=1,
        )
        # Bench + squat has no erector slot, so a level-1 back flare leaves the whole
        # template feasible; the squat support pool is where the preference is visible.
        pools = generator.candidate_pools(
            instance.connection, for_date="2024-01-15", session_type="bench_squat"
        )
        assert "ssb_squat" in pools.pools["squat_support"]
        assert "belt_squat" in pools.pools["squat_support"]
        skip = {alt for _g, alts in pools.template.choose_one for alt in alts[1:]}
        base = {
            slot.id: pools.pools[slot.id][0]
            for slot in pools.template.slots if slot.id not in skip
        }
        ssb = {**base, "squat_support": "ssb_squat"}
        belt = {**base, "squat_support": "belt_squat"}
        inputs = EvaluationInputs()
        high = evaluator.evaluate_assignment(
            instance.connection,
            for_date="2024-01-15",
            base_template=pools.template,
            assignment=ssb,
            candidate_pools=pools.pools,
            inputs=inputs,
        )
        low = evaluator.evaluate_assignment(
            instance.connection,
            for_date="2024-01-15",
            base_template=pools.template,
            assignment=belt,
            candidate_pools=pools.pools,
            inputs=inputs,
        )
        off = evaluator.evaluate_assignment(
            instance.connection,
            for_date="2024-01-15",
            base_template=pools.template,
            assignment=belt,
            candidate_pools=pools.pools,
            inputs=inputs,
            injury_preference_enabled=False,
        )
    assert low.components.injury_load < high.components.injury_load
    assert low.quality_key < high.quality_key
    assert off.components.injury_load == 0.0


def test_required_top_set_on_the_safer_primary_compound_has_no_usable_load() -> None:
    with store() as instance:
        repositories.append_symptom(
            instance.connection,
            logged_on="2024-01-15",
            timing="pre_session",
            region="low_back",
            level=1,
        )
        # Drop the erector slot (a direct back link) so the level-1 flare leaves a feasible
        # template; the point under test is the top-set decision, not slot omission.
        full = templates.SessionTemplate.load("squat")
        slots = tuple(slot for slot in full.slots if slot.id != "erector")
        base = full.pruned({slot.id for slot in slots})
        pools = {slot.id: tuple(slot.members) for slot in slots}
        pools["squat_main"] = ("ssb_squat", "belt_squat")
        skip = {alt for _g, alts in base.choose_one for alt in alts[1:]}
        assignment = {
            slot.id: pools[slot.id][0] for slot in slots if slot.id not in skip
        }
        assignment["squat_main"] = "belt_squat"
        evaluated = evaluator.evaluate_assignment(
            instance.connection,
            for_date="2024-01-15",
            base_template=base,
            assignment=assignment,
            candidate_pools=pools,
            inputs=EvaluationInputs(top_set_intent="required"),
        )
    top_set = evaluated.prescription.notes["top_set"]
    # Belt squat is now a top-set-eligible primary compound, so the injury-preference
    # outside-policy waiver no longer applies; the fixture has no belt-squat load to use.
    assert top_set["status"] == "unsatisfied"
    assert top_set["reason_code"] == "no_usable_load"


@pytest.mark.python_paths
def test_enabled_resolver_rejects_selection_override(monkeypatch) -> None:
    with store() as instance:
        settings_profile.save(
            instance.connection,
            set_values={"resolver.enabled": True},
            resolver_enable_confirmed=True,
            effective_from="2024-01-01",
        )
        monkeypatch.setattr(
            resolver.generator, "candidate_pools", lambda *args, **kwargs: _pools()
        )
        try:
            build_prescription(
                instance.connection,
                for_date="2024-01-15",
                session_type="squat",
                apply_selection=True,
            )
        except ValueError as exc:
            assert "cannot apply selection" in str(exc)
        else:
            raise AssertionError("resolver must reject selection override")


def test_build_resolved_loads_history_once_for_every_evaluation(monkeypatch) -> None:
    """Four candidate builds share one enriched history frame."""
    _without_required_patterns(monkeypatch)
    loads: list[int] = []
    real_load = History.load.__func__
    real_from_store = History.from_store.__func__

    @classmethod
    def counting_load(cls, conn, **kwargs):
        loads.append(1)
        return real_load(cls, conn, **kwargs)

    @classmethod
    def counting_from_store(cls, store, **kwargs):
        loads.append(1)
        return real_from_store(cls, store, **kwargs)

    # The resolver reads through the view, so the view entry point is what counts.
    monkeypatch.setattr(History, "load", counting_load)
    monkeypatch.setattr(History, "from_store", counting_from_store)
    with store() as instance:
        settings_profile.save(
            instance.connection,
            set_values={"resolver.enabled": True},
            resolver_enable_confirmed=True,
            effective_from="2024-01-01",
        )
        wide = replace(
            _pools(),
            pools={
                "power": ("box_jump",),
                "squat_main": (
                    "ssb_squat", "competition_squat", "belt_squat", "split_squat",
                ),
            },
        )
        monkeypatch.setattr(
            resolver.generator, "candidate_pools", lambda *args, **kwargs: wide
        )
        resolved = resolver.build_resolved(
            instance.connection,
            for_date="2024-01-15",
            session_type="squat",
            inputs=EvaluationInputs(minimum_target_minutes=30, top_set_intent="off"),
        )

    assert resolved.beam.as_dict()["evaluated"] == 4
    assert len(loads) == 1

def test_build_resolved_evaluates_rules_once_for_every_evaluation(monkeypatch) -> None:
    """Four candidate builds share one rule evaluation for the same context."""
    _without_required_patterns(monkeypatch)
    from strength_coach.prescribe import engine

    calls: list[int] = []
    real_evaluate = engine.evaluate

    def counting_evaluate(document, context, **kwargs):
        calls.append(1)
        return real_evaluate(document, context, **kwargs)

    monkeypatch.setattr(engine, "evaluate", counting_evaluate)
    with store() as instance:
        settings_profile.save(
            instance.connection,
            set_values={"resolver.enabled": True},
            resolver_enable_confirmed=True,
            effective_from="2024-01-01",
        )
        wide = replace(
            _pools(),
            pools={
                "power": ("box_jump",),
                "squat_main": (
                    "ssb_squat", "competition_squat", "belt_squat", "split_squat",
                ),
            },
        )
        monkeypatch.setattr(
            resolver.generator, "candidate_pools", lambda *args, **kwargs: wide
        )
        resolved = resolver.build_resolved(
            instance.connection,
            for_date="2024-01-15",
            session_type="squat",
            inputs=EvaluationInputs(minimum_target_minutes=30, top_set_intent="off"),
        )

    assert resolved.beam.as_dict()["evaluated"] == 4
    assert len(calls) == 1




def test_search_merges_calibration_targets_deterministically(monkeypatch) -> None:
    """Candidate targets return per evaluation and merge once, in evaluation order."""
    from strength_coach.prescribe import engine

    monkeypatch.setattr(
        resolver.History, "from_store",
        classmethod(lambda cls, store, **kwargs: None),
    )
    monkeypatch.setattr(
        engine, "calibration_id_for", lambda target, for_date: target,
    )
    evaluations = (
        SimpleNamespace(calibration_targets=("a", "b")),
        SimpleNamespace(calibration_targets=("b", "c")),
    )
    result = SimpleNamespace(evaluated=evaluations)
    monkeypatch.setattr(resolver.beam_mod, "search", lambda *args, **kwargs: result)
    sink: list[str] = []
    pools = SimpleNamespace(
        template=SimpleNamespace(),
        pools={},
        required_patterns=(),
        candidate_patterns={},
    )
    outcome = resolver._search_assignments(
        SimpleNamespace(taxonomy=None),
        for_date="2024-01-15",
        session_type="squat",
        pools=pools,
        inputs=EvaluationInputs(pending=sink, policy_result=object()),
        settings=SimpleNamespace(injury_preference_enabled=False),
        effective_beam_config=resolver.beam_mod.BeamConfig(),
        seed=42,
    )
    assert outcome is result
    assert sink == ["a", "b", "c"]


def test_search_escalates_and_records_the_actual_attempt(monkeypatch) -> None:
    """A truncated no-feasible finalist retries wider and records the used config.

    The reflection is deliberately contract-level: the snapshot
    must not claim the configured first-pass limits produced a winner
    found by a later attempt.
    """
    monkeypatch.setattr(
        resolver.History, "from_store",
        classmethod(lambda cls, store, **kwargs: None),
    )
    attempts = (
        resolver.beam_mod.BeamResult(
            best=None, diagnostic=None, evaluated=(), pruned=0,
            truncated=True, candidate_cap_applied=False,
            evaluation_budget_applied=False, candidate_ids_removed=0,
            structural_pruned=0, final_assignments_pruned=0,
            exhaustive=False, reason="no feasible finalist",
        ),
        resolver.beam_mod.BeamResult(
            best=SimpleNamespace(as_dict=lambda: {}),
            diagnostic=None, evaluated=(), pruned=0,
            truncated=False, candidate_cap_applied=False,
            evaluation_budget_applied=False, candidate_ids_removed=0,
            structural_pruned=0, final_assignments_pruned=0,
            exhaustive=True, reason="found",
        ),
    )
    seen = []

    def fake_search(*args, **kwargs):
        seen.append(kwargs["config"])
        return attempts[len(seen) - 1]

    monkeypatch.setattr(resolver.beam_mod, "search", fake_search)
    outcome = resolver._search_assignments(
        SimpleNamespace(taxonomy=None),
        for_date="2024-01-15",
        session_type="squat",
        pools=SimpleNamespace(
            template=SimpleNamespace(),
            pools={},
            required_patterns=(),
            candidate_patterns={},
        ),
        inputs=EvaluationInputs(pending=[], policy_result=object()),
        settings=SimpleNamespace(injury_preference_enabled=False),
        effective_beam_config=resolver.beam_mod.BeamConfig(),
        seed=42,
    )
    assert len(seen) == 2
    assert seen[0].width == 4
    assert seen[1].width == 16
    assert seen[1].max_candidates_per_slot == 12
    assert seen[1].max_full_evaluations == 16
    assert outcome.search_attempts == 2
    assert outcome.beam_config_used == seen[1]
    recorded = outcome.as_dict()
    assert recorded["search_attempts"] == 2
    assert recorded["beam_config_used"]["width"] == 16


def test_the_full_evaluation_budget_is_profile_writable(monkeypatch) -> None:
    """Lowering it is a speed/coverage trade, so the value must reach the prescription."""
    _without_required_patterns(monkeypatch)
    wide = replace(
        _pools(),
        pools={
            "power": ("box_jump",),
            "squat_main": (
                "ssb_squat", "competition_squat", "belt_squat", "split_squat",
            ),
        },
    )
    with store() as instance:
        settings_profile.save(
            instance.connection,
            set_values={"resolver.enabled": True, "resolver.full_evaluations": 2},
            resolver_enable_confirmed=True,
            effective_from="2024-01-01",
        )
        monkeypatch.setattr(
            resolver.generator, "candidate_pools", lambda *args, **kwargs: wide
        )
        resolved = resolver.build_resolved(
            instance.connection,
            for_date="2024-01-15",
            session_type="squat",
            inputs=EvaluationInputs(minimum_target_minutes=30, top_set_intent="off"),
        )

    assert resolved.beam.as_dict()["evaluated"] == 2
    assert resolved.generated_session["beam_config"]["max_full_evaluations"] == 2
    assert resolved.generated_session["beam_config"]["width"] == 4
    assert resolved.generated_session["beam_config_used"] == (
        resolved.generated_session["beam_config"]
    )
    assert resolved.generated_session["search_attempts"] == 1


def test_the_full_evaluation_budget_defaults_to_four() -> None:
    overrides: dict[str, object] = {}
    values = settings_profile.resolved_registry(overrides)
    assert values["resolver.full_evaluations"] == 4


def test_preview_payload_freezes_into_workout_start(monkeypatch) -> None:
    _without_required_patterns(monkeypatch)
    with store() as instance:
        settings_profile.save(
            instance.connection,
            set_values={"resolver.enabled": True},
            resolver_enable_confirmed=True,
            effective_from="2024-01-01",
        )
        monkeypatch.setattr(
            resolver.generator, "candidate_pools", lambda *args, **kwargs: _pools()
        )
        resolved = resolver.build_resolved(
            instance.connection,
            for_date="2024-01-15",
            session_type="squat",
            inputs=EvaluationInputs(minimum_target_minutes=30, top_set_intent="off"),
        )
        payload = server.prescription_dict(resolved.prescription)
        started = workout.start(
            instance.connection,
            for_date="2024-01-15",
            plan=payload,
        )
        frozen = workout.get(instance.connection, started["workout_id"])
    assert [item["exercise_id"] for item in frozen["plan"]["items"]] == [
        item["exercise_id"] for item in payload["items"]
    ]
    assert frozen["plan"]["generated_session"] == payload["generated_session"]


def test_resolver_top_set_executes_and_materialises_attribution(monkeypatch) -> None:
    _without_required_patterns(monkeypatch)
    with store() as instance:
        settings_profile.save(
            instance.connection,
            set_values={"resolver.enabled": True},
            resolver_enable_confirmed=True,
            effective_from="2024-01-01",
        )
        monkeypatch.setattr(
            resolver.generator, "candidate_pools", lambda *args, **kwargs: _pools()
        )
        resolved = resolver.build_resolved(
            instance.connection,
            for_date="2024-01-15",
            session_type="squat",
            inputs=EvaluationInputs(
                minimum_target_minutes=30, top_set_intent="required",
            ),
        )
        payload = server.prescription_dict(resolved.prescription)
        main = next(item for item in payload["items"] if item["exercise_id"] == "ssb_squat")
        groups = main["set_groups"]
        assert [group["group_index"] for group in groups] == [0, 1]
        assert all("role" not in group for group in groups)
        assert sum(group["sets"] for group in groups) == main["sets"]
        prescription_id = prescription_persistence.store_plan(
            instance.connection, payload
        )
        started = workout.start(
            instance.connection,
            for_date="2024-01-15",
            plan=payload,
            prescription_id=prescription_id,
        )
        import json

        persisted = instance.connection.execute(
            "SELECT exercise_id, sets, reps_low, reps_high, load_kg, rir_target, "
            "set_groups_json FROM prescription_item WHERE prescription_id = ? "
            "ORDER BY order_index",
            (prescription_id,),
        ).fetchall()
        persisted_main = next(row for row in persisted if row["exercise_id"] == "ssb_squat")
        assert persisted_main["sets"] == main["sets"]
        assert persisted_main["load_kg"] == main["load_kg"]
        assert json.loads(persisted_main["set_groups_json"]) == groups
        top = groups[0]
        back = groups[1]
        workout.add_set(
            instance.connection, started["workout_id"], exercise_id="ssb_squat",
            load_kg=top["load_kg"], reps=top["reps_low"], rir=top["rir_target"],
        )
        for _ in range(back["sets"]):
            workout.add_set(
                instance.connection, started["workout_id"], exercise_id="ssb_squat",
                load_kg=back["load_kg"], reps=back["reps_low"],
                rir=back["rir_target"],
            )
        workout.end(
            instance.connection, started["workout_id"], session_rpe=7, duration_min=30
        )
        logged = [
            (row["prescription_item_index"], row["set_role"])
            for row in instance.connection.execute(
                "SELECT prescription_item_index, set_role FROM clean_set "
                "WHERE session_id = ? ORDER BY set_id",
                (started["workout_id"],),
            )
        ]
        from strength_coach.features import strength_trend

        observations = strength_trend.observations(
            instance.connection, "ssb_squat", "2024-01-15", "2024-01-15"
        )
        second = workout.start(
            instance.connection,
            for_date="2024-01-15",
            plan={
                "for_date": "2024-01-15",
                "session_type": "squat",
                "items": [{
                    "exercise_id": "ssb_squat", "sets": 1, "reps_low": 5,
                    "reps_high": 5, "load_kg": 100.0, "rir_target": 2,
                }],
            },
        )
        workout.end(instance.connection, second["workout_id"], session_rpe=7, duration_min=10)
        day = history.list_training_days(instance.connection)["days"][0]
    # The plan identity is the item's order_index, not its display position.
    assert logged == [(main["order_index"], None)] * (1 + back["sets"])
    assert observations
    assert day["fragment_count"] == 2
    assert day["active_fragment_count"] == 2


def test_resolver_top_set_composes_with_budget_and_minimum_session(monkeypatch) -> None:
    _without_required_patterns(monkeypatch)
    with store() as instance:
        settings_profile.save(
            instance.connection,
            set_values={"resolver.enabled": True},
            resolver_enable_confirmed=True,
            effective_from="2024-01-01",
        )
        repositories.append_athlete_profile(
            instance.connection,
            effective_from="2024-01-01",
            sessions_per_week_target=1,
            max_session_minutes=30,
            volume_budget_enabled=True,
            main_lift_policy="preserve",
        )
        monkeypatch.setattr(
            resolver.generator, "candidate_pools", lambda *args, **kwargs: _pools()
        )
        resolved = resolver.build_resolved(
            instance.connection,
            for_date="2024-01-15",
            session_type="squat",
            inputs=EvaluationInputs(
                minimum_session=True,
                minimum_target_minutes=30,
                top_set_intent="required",
            ),
        )
        prescription = resolved.prescription
        main = next(item for item in prescription.items if item.exercise_id == "ssb_squat")
        assert prescription.notes["minimum_session"]["requested"] is True
        assert prescription.notes["volume_budget"]["enabled"] is True
        assert sum(group.sets for group in main.set_groups) == main.sets
        assert all(
            group.load_kg is not None for group in main.set_groups
        )


@pytest.mark.python_paths
def test_explicit_resolver_mode_cannot_silently_fall_back() -> None:
    with store() as instance, pytest.raises(ValueError, match="resolver.enabled is false"):
        build_prescription(
            instance.connection,
            for_date="2024-01-15",
            session_type="squat",
            use_resolver=True,
        )


def test_explicit_resolver_mode_rejects_a_template() -> None:
    with store() as instance:
        settings_profile.save(
            instance.connection,
            set_values={"resolver.enabled": True},
            resolver_enable_confirmed=True,
            effective_from="2024-01-01",
        )
        base = templates.SessionTemplate.load("squat")
        with pytest.raises(ValueError, match="cannot accept an explicit template"):
            build_prescription(
                instance.connection,
                for_date="2024-01-15",
                session_type="squat",
                template=base,
                use_resolver=True,
            )
        with pytest.raises(ValueError, match="explicit template"):
            build_prescription(
                instance.connection,
                for_date="2024-01-15",
                session_type="squat",
                template=base,
            )


def test_false_mode_stays_on_fixed_path_even_when_enabled() -> None:
    with store() as instance:
        settings_profile.save(
            instance.connection,
            set_values={"resolver.enabled": True},
            resolver_enable_confirmed=True,
            effective_from="2024-01-01",
        )
        prescription = build_prescription(
            instance.connection,
            for_date="2024-01-15",
            session_type="squat",
            use_resolver=False,
        )
    assert "resolver" not in prescription.notes


@pytest.mark.python_paths
def test_disabling_resolver_restores_fixed_path_without_data_loss() -> None:
    with store() as instance:
        baseline = build_prescription(
            instance.connection, for_date="2024-01-15", session_type="squat"
        )
        settings_profile.save(
            instance.connection,
            set_values={"resolver.enabled": True},
            resolver_enable_confirmed=True,
            effective_from="2024-01-01",
        )
        settings_profile.save(
            instance.connection,
            set_values={"resolver.enabled": False},
            effective_from="2024-01-02",
        )
        restored = build_prescription(
            instance.connection, for_date="2024-01-15", session_type="squat"
        )
    assert "resolver" not in restored.notes
    assert server.prescription_dict(restored) == server.prescription_dict(baseline)


def test_forecast_remains_fixed_option_c_while_resolver_is_enabled(monkeypatch) -> None:
    monkeypatch.setattr(
        "strength_coach.features.programme.schedule.next_session_type",
        lambda *args, **kwargs: "squat",
    )
    with store() as instance:
        settings_profile.save(
            instance.connection,
            set_values={"resolver.enabled": True},
            resolver_enable_confirmed=True,
            effective_from="2024-01-01",
        )
        entries = programme.build_programme(
            instance.connection,
            start="2024-01-15",
            weeks=1,
            per_week=1,
            start_session_type="squat",
        )
    assert entries
    assert all("resolver" not in entry.prescription.notes for entry in entries)


@pytest.mark.python_paths
def test_flag_off_public_serialization_is_identical() -> None:
    cases = (
        {},
        {"technique_throttle": True},
        {"top_set_intent": "required"},
        {"minimum_session": True, "minimum_target_minutes": 30},
    )
    with store() as instance:
        for inputs in cases:
            default = build_prescription(
                instance.connection,
                for_date="2024-01-15",
                session_type="squat",
                **inputs,
            )
            explicit = build_prescription(
                instance.connection,
                for_date="2024-01-15",
                session_type="squat",
                use_resolver=False,
                **inputs,
            )
            assert server.prescription_dict(default) == server.prescription_dict(explicit)
            assert default.as_rows() == explicit.as_rows()


@pytest.mark.python_paths
def test_assignment_search_failure_has_a_stage(monkeypatch) -> None:
    with store() as instance:
        settings_profile.save(
            instance.connection,
            set_values={"resolver.enabled": True},
            resolver_enable_confirmed=True,
            effective_from="2024-01-01",
        )
        monkeypatch.setattr(
            resolver.generator, "candidate_pools", lambda *args, **kwargs: _pools()
        )
        monkeypatch.setattr(
            resolver.beam_mod,
            "search",
            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("beam boom")),
        )
        with pytest.raises(resolver.ResolverBuildError) as caught:
            build_prescription(
                instance.connection,
                for_date="2024-01-15",
                session_type="squat",
                use_resolver=True,
            )
    assert caught.value.stage == "assignment_search"
    assert caught.value.beam_result is None
    assert "beam boom" in str(caught.value)


def test_invalid_resolver_failure_stage_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown resolver failure stage"):
        resolver.ResolverBuildError("not-a-stage", "boom")


@pytest.mark.python_paths
def test_a_volume_drop_builds_the_derived_session_before_dispatch(monkeypatch) -> None:
    """A drop day belongs to the drop branch, not to the resolver.

    The branch renames the session and owns its slots, which the resolver's evaluator rightly
    treats as an invalid assignment. Deciding it before dispatch keeps the day buildable with the
    resolver enabled instead of failing the request.
    """
    with drop_store() as instance:
        settings_profile.save(
            instance.connection,
            set_values={
                "resolver.enabled": True,
                "resolver.eligibility.auto_requires_can_do": False,
            },
            resolver_enable_confirmed=True,
            effective_from="2026-10-01",
        )
        repositories.append_athlete_profile(
            instance.connection,
            effective_from="2026-10-29",
            competition_date="2026-11-01",
            sessions_per_week_target=1,
            max_session_minutes=80,
            volume_budget_enabled=True,
            main_lift_policy="drop",
        )

        def _unexpected(*args, **kwargs):
            raise AssertionError(
                "the drop branch must be decided before resolver dispatch"
            )

        monkeypatch.setattr(resolver, "build_resolved", _unexpected)
        prescription = build_prescription(
            instance.connection,
            for_date="2026-10-29",
            session_type="hinge",
            drop_confirmed=True,
            use_resolver=True,
        )
    assert (
        prescription.session_type == "technique"
        or prescription.session_type.startswith("volume_fill_")
    )
    assert any("MOD-VOL-005" in warning for warning in prescription.warnings)


@pytest.mark.python_paths
def test_final_structural_integrity_is_rechecked(monkeypatch) -> None:
    with store() as instance:
        settings_profile.save(
            instance.connection,
            set_values={"resolver.enabled": True},
            resolver_enable_confirmed=True,
            effective_from="2024-01-01",
        )
        monkeypatch.setattr(
            resolver.generator, "candidate_pools", lambda *args, **kwargs: _pools()
        )
        invalid = SimpleNamespace(
            assignment=(("power", "box_jump"), ("squat_main", "ssb_squat")),
            assignment_preserved=True,
            session_replaced=False,
        )
        monkeypatch.setattr(
            resolver.beam_mod,
            "search",
            lambda *args, **kwargs: SimpleNamespace(best=invalid, reason="fake"),
        )
        with pytest.raises(resolver.ResolverBuildError) as caught:
            build_prescription(
                instance.connection,
                for_date="2024-01-15",
                session_type="squat",
                use_resolver=True,
            )
    assert caught.value.stage == "final_integrity"
    assert "required patterns" in str(caught.value)


@pytest.mark.python_paths
def test_evaluation_exception_has_the_evaluation_stage(monkeypatch) -> None:
    _without_required_patterns(monkeypatch)
    with store() as instance:
        settings_profile.save(
            instance.connection,
            set_values={"resolver.enabled": True},
            resolver_enable_confirmed=True,
            effective_from="2024-01-01",
        )
        monkeypatch.setattr(
            resolver.generator, "candidate_pools", lambda *args, **kwargs: _pools()
        )
        monkeypatch.setattr(
            resolver,
            "evaluate_assignment",
            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("eval boom")),
        )
        with pytest.raises(resolver.ResolverBuildError) as caught:
            build_prescription(
                instance.connection,
                for_date="2024-01-15",
                session_type="squat",
                use_resolver=True,
            )
    assert caught.value.stage == "prescription_evaluation"
    assert type(caught.value.cause).__name__ == "RuntimeError"
    assert "eval boom" in str(caught.value)


@pytest.mark.python_paths
def test_flag_off_volume_drop_serialization_is_identical() -> None:
    with store() as instance:
        repositories.append_athlete_profile(
            instance.connection,
            effective_from="2024-01-01",
            volume_budget_enabled=True,
        )
        default = build_prescription(
            instance.connection,
            for_date="2024-01-15",
            session_type="squat",
            drop_confirmed=True,
        )
        explicit = build_prescription(
            instance.connection,
            for_date="2024-01-15",
            session_type="squat",
            drop_confirmed=True,
            use_resolver=False,
        )
        assert server.prescription_dict(default) == server.prescription_dict(explicit)
        assert default.as_rows() == explicit.as_rows()


def test_prescription_fingerprint_canonical_and_material() -> None:
    base = resolver.prescription_input_fingerprint(
        for_date="2024-01-15",
        session_type="squat",
        assignment=(("power", "box_jump"), ("squat_main", "ssb_squat")),
        template_digest="t" * 64,
        policy_digest="p" * 64,
        catalogue_digest="c" * 64,
        stimulus_digest="s" * 64,
        inputs=EvaluationInputs(minimum_target_minutes=30, top_set_intent="required"),
        resolved={"b": 2, "a": 1, "nested": {"y": 2, "x": 1}},
        resolver_settings={"rotation": 0.2, "enabled": True},
        candidate_pools={"squat_main": ("ssb_squat",), "power": ("box_jump",)},
    )
    equivalent = resolver.prescription_input_fingerprint(
        for_date="2024-01-15",
        session_type="squat",
        assignment=(("power", "box_jump"), ("squat_main", "ssb_squat")),
        template_digest="t" * 64,
        policy_digest="p" * 64,
        catalogue_digest="c" * 64,
        stimulus_digest="s" * 64,
        inputs=EvaluationInputs(minimum_target_minutes=30, top_set_intent="required"),
        resolved={"a": 1, "nested": {"x": 1, "y": 2}, "b": 2},
        resolver_settings={"enabled": True, "rotation": 0.2},
        candidate_pools={"power": ("box_jump",), "squat_main": ("ssb_squat",)},
    )
    assert base == equivalent

    variants = (
        {"assignment": (("power", "box_jump"), ("squat_main", "competition_squat"))},
        {"assignment": (("squat_main", "ssb_squat"), ("power", "box_jump"))},
        {"policy_digest": "q" * 64},
        {"catalogue_digest": "d" * 64},
        {"stimulus_digest": "u" * 64},
        {"inputs": EvaluationInputs(minimum_target_minutes=31, top_set_intent="required")},
        {"inputs": EvaluationInputs(minimum_target_minutes=30, top_set_intent="off")},
        {"resolved": {"b": 2, "a": 1, "nested": {"y": 2, "x": 3}}},
        {"resolver_settings": {"rotation": 0.3, "enabled": True}},
        {"candidate_pools": {"squat_main": ("ssb_squat", "competition_squat")}},
        {"beam_config": resolver.beam_mod.BeamConfig(width=5)},
        {"beam_config": resolver.beam_mod.BeamConfig(max_candidates_per_slot=7)},
        {"beam_config": resolver.beam_mod.BeamConfig(max_full_evaluations=3)},
    )
    for change in variants:
        altered = {**{
            "for_date": "2024-01-15",
            "session_type": "squat",
            "assignment": (("power", "box_jump"), ("squat_main", "ssb_squat")),
            "template_digest": "t" * 64,
            "policy_digest": "p" * 64,
            "catalogue_digest": "c" * 64,
            "stimulus_digest": "s" * 64,
            "inputs": EvaluationInputs(minimum_target_minutes=30, top_set_intent="required"),
            "resolved": {"a": 1, "nested": {"x": 1, "y": 2}, "b": 2},
            "resolver_settings": {"enabled": True, "rotation": 0.2},
            "candidate_pools": {"power": ("box_jump",), "squat_main": ("ssb_squat",)},
        }, **change}
        assert resolver.prescription_input_fingerprint(**altered) != base

    with pytest.raises(TypeError, match="unexpected keyword argument"):
        resolver.prescription_input_fingerprint(
            for_date="2024-01-15",
            session_type="squat",
            assignment=(("power", "box_jump"),),
            template_digest="t" * 64,
            policy_digest="p" * 64,
            catalogue_digest="c" * 64,
            stimulus_digest="s" * 64,
            inputs=EvaluationInputs(),
            bogus_input=1,
            resolved={},
            resolver_settings={},
            candidate_pools={},
        )


def test_fingerprint_nonfinite_and_dataframe_schema_are_distinct() -> None:
    import pandas as pd

    assert resolver._canonical(float("nan")) != resolver._canonical("__nan__")
    assert resolver._canonical(float("inf")) != resolver._canonical("__inf__")
    assert resolver._canonical(float("-inf")) != resolver._canonical("__-inf__")
    assert resolver._canonical(-0.0) != resolver._canonical(0.0)
    assert resolver._canonical(-0.0) != resolver._canonical("__-0.0")

    int64 = pd.DataFrame({"value": [1, 2]}, dtype="int64")
    nullable = pd.DataFrame({"value": [1, 2]}, dtype="Int64")
    category = pd.DataFrame({"value": pd.Categorical(["a", "b"])})
    assert resolver._canonical(int64) != resolver._canonical(nullable)
    assert resolver._canonical(category) != resolver._canonical(
        pd.DataFrame({"value": ["a", "b"]})
    )


def test_prescription_fingerprint_digests_each_component_once(monkeypatch) -> None:
    paths: list[str] = []
    real = resolver.content_digest

    def counting(value, *, path="input"):
        paths.append(path)
        return real(value, path=path)

    monkeypatch.setattr(resolver, "content_digest", counting)
    resolver.prescription_input_fingerprint(
        for_date="2024-01-15",
        session_type="squat",
        assignment=(("power", "box_jump"),),
        template_digest="t" * 64,
        policy_digest="p" * 64,
        catalogue_digest="c" * 64,
        stimulus_digest="s" * 64,
        inputs=EvaluationInputs(minimum_target_minutes=30),
        resolved={"a": 1},
        resolver_settings={"enabled": True},
        candidate_pools={"power": ("box_jump",)},
    )
    assert paths == [
        "inputs",
        "resolved_settings",
        "resolver_settings",
        "candidate_pools",
        "beam_config",
    ]


def test_prescription_fingerprint_is_stable_and_frame_sensitive() -> None:
    import pandas as pd

    def fingerprint(frame):
        return resolver.prescription_input_fingerprint(
            for_date="2024-01-15",
            session_type="squat",
            assignment=(("power", "box_jump"),),
            template_digest="t" * 64,
            policy_digest="p" * 64,
            catalogue_digest="c" * 64,
            stimulus_digest="s" * 64,
            inputs=EvaluationInputs(history={"sets": frame}),
            resolved={},
            resolver_settings={},
            candidate_pools={},
        )

    frame = pd.DataFrame({"value": [1.0, float("nan")]})
    assert fingerprint(frame) == fingerprint(frame.copy())
    changed = frame.copy()
    changed.loc[0, "value"] = 2.0
    assert fingerprint(frame) != fingerprint(changed)
    nullable = pd.DataFrame({"value": [1.0, float("nan")]}, dtype="Float64")
    assert fingerprint(frame) != fingerprint(nullable)


@pytest.mark.python_paths
def test_resolver_failure_has_a_structured_stage(monkeypatch) -> None:
    with store() as instance:
        settings_profile.save(
            instance.connection,
            set_values={"resolver.enabled": True},
            resolver_enable_confirmed=True,
            effective_from="2024-01-01",
        )
        monkeypatch.setattr(
            resolver.generator,
            "candidate_pools",
            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("pool boom")),
        )
        with pytest.raises(resolver.ResolverBuildError) as caught:
            build_prescription(
                instance.connection,
                for_date="2024-01-15",
                session_type="squat",
                use_resolver=True,
            )
    assert caught.value.stage == "pool_generation"
    assert type(caught.value.cause).__name__ == "RuntimeError"
    assert caught.value.as_dict()["cause"]["message"] == "pool boom"

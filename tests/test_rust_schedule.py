"""The core's session choice (``--schedule-only``, issue #157 B2/B3).

The programme forecast keeps the Python scheduler, so the two must agree. Synthetic data.
"""

from __future__ import annotations

import random
import sqlite3

import pytest
from test_rust_corpus import build_synthetic_store
from test_rust_prescriber import RUST_CLI, _enable, _save, requires_cli

from strength_coach import settings_profile
from strength_coach.prescribe import (
    generator,
    rust_export,
    rust_prescriber,
    schedule,
    session_choice,
    templates,
)
from strength_coach.prescribe.resolver import ResolverBuildError
from strength_coach.prescribe.store_view import StoreView
from strength_coach.store import db, repositories

DATES = ("2026-02-02", "2026-03-18", "2026-05-11", "2026-07-20", "2026-09-07")
REGIONS = ("low_back", "knee", "shoulder", "elbow", "hip")


@pytest.fixture(scope="module")
def base():
    store = build_synthetic_store(":memory:", sessions=36)
    _enable(store.connection, RUST_CLI)
    store.connection.commit()
    yield store
    store.close()


def _copy(base: db.Store, tmp_path, name: str) -> db.Store:
    path = tmp_path / f"{name}.db"
    target = sqlite3.connect(path)
    base.connection.backup(target)
    target.close()
    return db.Store(str(path))


def _candidates(conn) -> list[str]:
    view = StoreView.from_connection(conn, DATES[-1])
    ids: set[str] = set()
    for session_type in templates.SESSION_TYPES:
        for slot in generator._template_for_store(view, session_type).slots:
            ids.update(slot.members)
    return sorted(ids)


def _block(conn, exercise_ids, *, will_do: bool = False) -> None:
    for exercise_id in exercise_ids:
        repositories.append_exercise_suitability(
            conn, exercise_id=exercise_id, rated_on="2026-01-15",
            can_do=will_do, will_do=False, feels_bad=False,
        )


def _python_choice(conn, for_date: str) -> str:
    schedule._SCHEDULE_CACHE.clear()
    schedule._AVAILABILITY_CACHE.clear()
    try:
        return schedule.next_session_type(conn, for_date)
    except schedule.NoSessionAvailable:
        return "accessory"


def _assert_parity(conn, for_date: str, where: str) -> tuple[str, dict[str, str]]:
    expected = _python_choice(conn, for_date)
    view = StoreView.from_connection(conn, for_date)
    detail = schedule._availability_detail(view, for_date)
    # Known difference: Python's bench alternation can pick a blocked bench session while
    # the other one is trainable; the core takes the trainable one.
    other = {"bench_squat": "bench_hinge", "bench_hinge": "bench_squat"}.get(expected)
    if other is not None and not detail[expected][0] and detail[other][0]:
        expected = other
    choice = rust_prescriber.schedule_session(conn, for_date=for_date)
    assert choice.session_type == expected, f"{where} {for_date}: {choice.reasons}"
    unavailable = {name: reason for name, (ok, reason) in detail.items() if not ok}
    assert set(choice.reasons) == set(unavailable), f"{where} {for_date}"
    if view.resolver_settings.enabled:
        assert dict(choice.reasons) == unavailable, f"{where} {for_date}"
    return choice.session_type, dict(choice.reasons)


@requires_cli
def test_parity_over_history(base):
    chosen = {_assert_parity(base.connection, day, "history")[0] for day in DATES}
    assert len(chosen) > 1


@requires_cli
@pytest.mark.parametrize("pool_aware", (True, False))
def test_parity_under_random_restrictions(base, tmp_path, pool_aware):
    ids = _candidates(base.connection)
    chosen: set[str] = set()
    blocked: set[str] = set()
    for trial in range(24):
        rng = random.Random(trial)
        store = _copy(base, tmp_path, f"trial{trial}")
        try:
            conn = store.connection
            settings_profile.save(
                conn,
                set_values={
                    "resolver.enabled": pool_aware,
                    "resolver.eligibility.auto_requires_can_do": rng.random() < 0.7,
                    "resolver.eligibility.unrated_mode": rng.choice(("confirm", "exclude")),
                },
                effective_from="2000-01-01",
                resolver_enable_confirmed=True,
            )
            share = rng.choice((0.1, 0.4, 0.75, 0.95, 1.0))
            _block(conn, [i for i in ids if rng.random() < share],
                   will_do=rng.random() < 0.5)
            for exercise_id in ids:
                if rng.random() < 0.3:
                    conn.execute(
                        "INSERT OR REPLACE INTO exercise_dwell_state "
                        "(exercise_id, done_count, updated_at) VALUES (?, ?, ?)",
                        (exercise_id, rng.randrange(8), "2026-01-02T00:00:00+00:00"),
                    )
            if rng.random() < 0.5:
                repositories.append_symptom(
                    conn, logged_on="2026-09-05", timing="next_morning",
                    region=rng.choice(REGIONS), level=rng.randrange(1, 4),
                )
            conn.commit()
            session_type, reasons = _assert_parity(conn, DATES[-1], f"trial {trial}")
            chosen.add(session_type)
            blocked.update(reasons)
        finally:
            store.close()
    assert len(chosen) > 1
    if pool_aware:
        assert "accessory" in chosen and blocked


@requires_cli
@pytest.mark.parametrize("pool_aware", (True, False))
def test_a_cannot_do_rating_vetoes_the_default_main_lift(base, tmp_path, pool_aware):
    store = _copy(base, tmp_path, "cannot")
    try:
        conn = store.connection
        settings_profile.save(
            conn,
            set_values={
                "resolver.enabled": pool_aware,
                "resolver.eligibility.auto_requires_can_do": False,
            },
            effective_from="2000-01-01",
            resolver_enable_confirmed=True,
        )
        view = StoreView.from_connection(conn, DATES[-1])
        # Every squat main-lift candidate: no substitute is left either.
        squat = generator._template_for_store(view, "squat")
        _block(conn, squat.main_slot.members)
        conn.commit()
        choice = session_choice.choose(conn, DATES[-1])
        assert "squat" in choice.reasons and choice.session_type != "squat"
    finally:
        store.close()


@requires_cli
def test_no_main_lift_answers_accessory_with_the_fill_target(base, tmp_path):
    store = _copy(base, tmp_path, "none")
    try:
        conn = store.connection
        _block(conn, _candidates(conn))
        conn.commit()
        choice = session_choice.choose(conn, DATES[-1])
        assert choice.accessory_fallback and choice.session_type == "accessory"
        view = StoreView.from_connection(conn, DATES[-1])
        assert choice.target_minutes == min(view.features.minimum_session.targets_minutes)
        assert set(choice.reasons) == set(templates.SESSION_TYPES)
        with pytest.raises(schedule.NoSessionAvailable):
            session_choice.choose(conn, DATES[-1], accessory_fallback=False)
    finally:
        store.close()


def test_a_core_failure_refuses_without_a_python_choice(base, tmp_path, monkeypatch):
    store = _copy(base, tmp_path, "broken")
    try:
        conn = store.connection
        link = tmp_path / "resolver-cli"
        link.symlink_to(RUST_CLI)
        _save(conn, {"rust_resolver.cli_path": str(link)})
        link.unlink()
        monkeypatch.setattr(
            schedule, "next_session_type",
            lambda *args, **kwargs: pytest.fail("Python scheduled flag-on"),
        )
        with pytest.raises(ResolverBuildError):
            session_choice.choose(conn, DATES[-1])
    finally:
        store.close()


def test_the_schedule_document_is_narrow(base):
    document = rust_export.build_schedule_document(base.connection, for_date=DATES[-1])
    assert set(document) == {
        "schema_version", "date", "recent_session_types", "pool_aware", "session_types",
        "safety", "eligibility", "dwell", "fallback", "rotation",
    }

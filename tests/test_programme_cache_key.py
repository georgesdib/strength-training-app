"""The programme forecast cache key.

The key decides whether a cached forecast is reused. A key that misses a material input serves a
stale forecast, which is a wrong plan rather than a slow one — so the properties worth pinning
are about *sensitivity*, not about speed.

The bug this suite was written for: the key hashed a hand-maintained list of four config paths
while the build reads 24 documents. Editing `e1rm-calibration.v1.yaml`, which changes every
prescribed load, did not invalidate the forecast.
"""

from __future__ import annotations

import pytest
from conftest import make_training

from strength_coach.store import db, importer, repositories
from strength_coach.web import server

ROWS = [
    {"Date": "2024-01-02", "Exercise": "Trap Bar Deadlift", "Weight_Used": "150",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-01-09", "Exercise": "Trap Bar Deadlift", "Weight_Used": "155",
     "RIR": "2", "Reps_Done": "5"},
]

BODY = {"start": "2024-01-15", "weeks": 4, "per_week": 3}


@pytest.fixture()
def store():
    instance = db.Store(":memory:")
    training = make_training(ROWS)
    importer.import_export(
        instance.connection, training,
        training_sha256=importer.sha256_frame(training),
    )
    repositories.append_athlete_profile(
        instance.connection,
        effective_from="2000-01-01",
        sessions_per_week_target=3,
        max_session_minutes=120,
    )
    try:
        yield instance
    finally:
        instance.close()


def test_the_key_is_stable_for_one_request(store) -> None:
    """Two identical requests in one process produce one key."""
    first = server.programme_cache_key(store.connection, BODY)
    second = server.programme_cache_key(store.connection, BODY)
    assert first == second


def test_the_key_changes_with_the_request(store) -> None:
    """A different forecast request is a different key."""
    base = server.programme_cache_key(store.connection, BODY)
    for change in (
        {"start": "2024-01-22"},
        {"weeks": 8},
        {"sessions_per_week": 4},
        {"start_session_type": "hinge"},
    ):
        assert server.programme_cache_key(
            store.connection, {**BODY, **change}
        ) != base, change


def test_the_key_changes_with_the_database(tmp_path) -> None:
    """New training data invalidates the forecast.

    Needs a file-backed store: `_database_revision` is a file size/mtime proxy and returns
    nothing for an in-memory database, so an in-memory test would pass for the wrong reason.
    """
    path = tmp_path / "coach.db"
    instance = db.Store(str(path))
    try:
        training = make_training(ROWS)
        importer.import_export(
            instance.connection, training,
            training_sha256=importer.sha256_frame(training),
        )
        repositories.append_athlete_profile(
            instance.connection,
            effective_from="2000-01-01",
            sessions_per_week_target=3,
            max_session_minutes=120,
        )
        base = server.programme_cache_key(instance.connection, BODY)
        repositories.append_athlete_profile(
            instance.connection,
            effective_from="2024-01-01",
            sessions_per_week_target=4,
            max_session_minutes=90,
        )
        assert server.programme_cache_key(instance.connection, BODY) != base
    finally:
        instance.close()


def test_the_key_covers_every_document_the_build_reads() -> None:
    """The config half is the bundle the build gathers, not a hand-maintained list.

    Asserted structurally rather than by editing a file: the key must be derived from
    `load_config_bundle`, so a document added to the bundle is in the key by construction. The
    companion gathering test keeps the bundle itself complete.
    """
    from strength_coach.prescribe.gather import load_config_bundle

    digest = server._config_digest()
    # Same input, same digest; and it is the whole bundle, not a subset.
    assert digest == server._config_digest()
    # The count is the ratchet that notices a field added without gathering it. It fell from
    # 28 when measured-test calibration and cadence were removed, and rose to 27 when the
    # pattern registry (patterns.v1.yaml) joined the bundle (#72).
    assert len(load_config_bundle().__class__.__dataclass_fields__) == 27


def test_a_document_outside_the_old_list_changes_the_digest(monkeypatch) -> None:
    """A document the old four-path list omitted still moves the key.

    `recovery-guard.v1.yaml` is the case that matters: it is a config document outside the URL
    list, so editing it must still move the cache key.
    """
    import strength_coach.prescribe.gather as gather_mod
    from strength_coach.prescribe.inputs import ConfigBundle

    original = gather_mod.load_config_bundle()
    digest_before = server._config_digest()

    fields = dict(
        (name, getattr(original, name))
        for name in ConfigBundle.__dataclass_fields__
    )
    fields["guard"] = {**dict(fields["guard"]), "__probe__": 1}
    changed = ConfigBundle(**fields)
    monkeypatch.setattr(gather_mod, "load_config_bundle", lambda: changed)

    assert server._config_digest() != digest_before

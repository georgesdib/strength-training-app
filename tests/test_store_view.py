"""The read-only store view the core is allowed to depend on.

Two properties are tested:

1. **Parity.** Every read returns what the underlying query returns for the same arguments, so
   introducing the view cannot change a prescription.
2. **No write surface.** The view has no `execute`, cursor, commit or append path, so the core
   cannot reach the database except through the named reads. That is the whole point of the
   type; a write method appearing here would silently reopen the boundary.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from conftest import make_training

from strength_coach import settings_profile
from strength_coach.prescribe import volume_budget
from strength_coach.prescribe.resolver_settings import ResolverSettings
from strength_coach.prescribe.store_view import StoreView
from strength_coach.store import db, importer, queries

ROWS = [
    {"Date": "2026-11-02", "Exercise": "Trap Bar Deadlift", "Weight_Used": "150",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": "2026-11-05", "Exercise": "Trap Bar Deadlift", "Weight_Used": "155",
     "RIR": "1", "Reps_Done": "3"},
    {"Date": "2026-11-09", "Exercise": "Safety Squat Bar", "Weight_Used": "100",
     "RIR": "2", "Reps_Done": "5"},
]


@pytest.fixture()
def store():
    instance = db.Store(":memory:")
    training = make_training(ROWS)
    importer.import_export(
        instance.connection, training,
        training_sha256=importer.sha256_frame(training),
    )
    try:
        yield instance
    finally:
        instance.close()


@pytest.fixture()
def view(store) -> StoreView:
    return StoreView.from_connection(store.connection, "2026-11-10")


def test_view_has_no_write_or_raw_query_surface(view: StoreView) -> None:
    """Nothing on the view can execute arbitrary SQL or write."""
    for forbidden in ("execute", "executemany", "executescript", "cursor", "commit", "rollback"):
        assert not hasattr(view, forbidden), forbidden
    writes = [
        name for name in dir(view)
        if name.startswith(("append_", "insert_", "save_", "delete_", "record_"))
    ]
    assert writes == []


def test_reads_match_the_queries(view: StoreView) -> None:
    """Each named read is the query it replaces, with the same arguments."""
    conn = view.conn
    assert view.athlete_profile(as_of="2026-11-10") == queries.athlete_profile(
        conn, as_of="2026-11-10"
    )
    assert view.athlete_constraints(as_of="2026-11-10") == queries.athlete_constraints(
        conn, as_of="2026-11-10"
    )
    assert view.exercise_suitability(as_of="2026-11-10") == queries.exercise_suitability(
        conn, as_of="2026-11-10"
    )
    assert view.sessions(start="2026-11-01", end="2026-11-10").equals(
        queries.sessions(conn, start="2026-11-01", end="2026-11-10")
    )
    assert view.clean_sets(start="2026-11-01", end="2026-11-10").equals(
        queries.clean_sets(conn, start="2026-11-01", end="2026-11-10")
    )
    assert view.volume_exemptions(
        start="2026-11-01", end="2026-11-10"
    ) == queries.volume_exemptions(conn, start="2026-11-01", end="2026-11-10")
    assert view.declared_breaks() == queries.declared_breaks(conn)
    assert view.latest_region_symptom("2026-11-10", region="low_back") == (
        queries.latest_region_symptom(conn, "2026-11-10", region="low_back")
    )


def test_session_level_reads_match_the_queries(view: StoreView) -> None:
    """The session-scoped reads take their key explicitly and match."""
    session_id = str(view.sessions(start="2026-11-01", end="2026-11-10").iloc[0]["session_id"])
    assert view.session_clean_sets(session_id) == queries.session_clean_sets(
        view.conn, session_id
    )
    assert view.e1rm_override("trap_bar_deadlift", "2026-11-10") == queries.e1rm_override(
        view.conn, "trap_bar_deadlift", "2026-11-10"
    )


def test_snapshot_keeps_reads_identical(view: StoreView) -> None:
    """Scoping a build to the clean-set snapshot does not change what a read returns."""
    before = view.clean_sets(start="2026-11-01", end="2026-11-10")
    with view.snapshot():
        inside = view.clean_sets(start="2026-11-01", end="2026-11-10")
    assert inside.equals(before)


def test_resolved_settings_match_the_engine_gather(store) -> None:
    """The view's settings are exactly what the engine resolves for the same date."""
    conn = store.connection
    settings_profile.save(
        conn,
        set_values={"budget": {"tolerance": 0.15}, "undulation.cycle_weeks": 3},
        effective_from="2026-11-01",
    )
    view = StoreView.from_connection(conn, "2026-11-10")
    assert view.features == settings_profile.feature_settings(
        conn, "2026-11-10", config=view.config
    )
    assert view.resolver_settings == ResolverSettings.load(conn, "2026-11-10")
    assert view.budget == replace(
        volume_budget.BudgetConfig.load(conn=conn, on_date="2026-11-10"),
        source_path=Path(),
    )
    assert view.budget.tolerance == 0.15


def test_resolved_decisions_match_the_feature_calls(view: StoreView) -> None:
    """The decision helpers are the feature calls, with the injected config."""
    from strength_coach.features import high_intensity_exposure, test_cadence

    assert view.required_target() == 120
    assert view.exposure_status() == high_intensity_exposure.status(
        view.conn, "2026-11-10", config=view.features.exposure,
    )
    assert view.test_cadence_status() == test_cadence.status(
        view.conn, "2026-11-10", config=view.features.test_cadence,
    )
    assert view.exposure_report().signal == "unknown"


def test_injected_config_is_used_rather_than_the_file(store) -> None:
    """A supplied bundle wins: editing the shipped file cannot change an injected build."""
    injected = replace(
        StoreView.from_connection(store.connection, "2026-11-10").config,
        exposure_ratio={"high_ratio": 9.5},
    )
    view = StoreView.from_connection(store.connection, "2026-11-10", config=injected)
    assert view.config.exposure_ratio["high_ratio"] == 9.5
    assert view.config.thresholds == injected.thresholds


# --- the bridge ratchet ----------------------------------------------------

#: Files in the prescription core that may still reach through the view to a connection.
_CORE_DIR = Path(__file__).resolve().parents[1] / "strength_coach" / "prescribe"

#: A temporary bridge is written `store.conn` and marked with a `# bridge:` comment.
_BRIDGE_MARKER = "# bridge:"

#: The number of bridges that may exist. It is zero: the conversion is complete. Raising this
#: is a deliberate, reviewable regression of the core boundary, which is the point of a ratchet.
MAX_BRIDGES = 0


def _bridge_lines() -> list[str]:
    """Every `store.conn` bridge in the core, as `path:line: text`."""
    found: list[str] = []
    for path in sorted(_CORE_DIR.glob("*.py")):
        for number, text in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if _BRIDGE_MARKER in text and "store.conn" in text:
                found.append(f"{path.name}:{number}: {text.strip()}")
    return found


def test_the_core_has_no_connection_bridges() -> None:
    """The build path reads through `StoreView`, never through `store.conn`.

    A bridge is how a partially converted build stays correct: an unconverted callee still
    wants a connection, so the caller hands it `store.conn`. They were useful while the
    conversion was in progress and are a liability now, because each one is a place the core
    can reach the database without a named read. This test is the ratchet: the count may fall,
    it may not rise.
    """
    bridges = _bridge_lines()
    assert len(bridges) <= MAX_BRIDGES, (
        f"{len(bridges)} store.conn bridge(s) in the core, at most {MAX_BRIDGES} allowed:\n"
        + "\n".join(bridges)
    )

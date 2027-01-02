"""No-session availability and the explicit injury-modified minimum session."""

from __future__ import annotations

import json
import urllib.error
import urllib.request

import pytest
from conftest import make_training, serving

from strength_coach import settings_profile
from strength_coach.features import injury_signal
from strength_coach.prescribe import (
    build_prescription,
    generator,
    minimum_session,
    schedule,
)
from strength_coach.rules import RuleContext
from strength_coach.store import db, importer, repositories
from strength_coach.utils import exercises
from strength_coach.web import ios_plan_worker
from strength_coach.web.server import create_server

DAY = "2024-01-15"
ROWS = [
    {"Date": "2024-01-01", "Exercise": "Safety Squat Bar", "Weight_Used": "100",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-01-01", "Exercise": "Competition Bench Press", "Weight_Used": "80",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-01-01", "Exercise": "Trap Bar Deadlift", "Weight_Used": "140",
     "RIR": "2", "Reps_Done": "5"},
]
def _candidate_history() -> list[dict[str, str]]:
    """One row per taxonomy exercise so resolver alternatives have an executable load."""
    rows: list[dict[str, str]] = []
    for entity in exercises.taxonomy().entities.values():
        names = entity.get("log_names") or []
        if not names:
            continue
        rows.append({
            "Date": "2024-01-01",
            "Exercise": str(names[0]).strip(),
            "Weight_Used": "0" if entity.get("bodyweight_type") else "20",
            "RIR": "2",
            "Reps_Done": "10",
        })
    return rows


CANDIDATE_HISTORY = _candidate_history()

# The knee-flexion slot's default changed to this lift; lower-body minimum-session
# tests need one history row so the slot has a resolvable load.
KNEE_HISTORY = [
    {"Date": "2024-01-01", "Exercise": "Seated Cable Leg Curl", "Weight_Used": "40",
     "RIR": "2", "Reps_Done": "10"},
]
# Everything an upper-body flare would block: the bench support slot, rows, presses.
BLOCKED = (
    "horizontal_push", "horizontal_pull", "vertical_push", "vertical_pull",
)


def _seed(
    conn, *, block_mains: bool = False, constraint: bool = True,
    extra_rows: tuple[dict[str, str], ...] = (),
) -> None:
    training = make_training(ROWS + CANDIDATE_HISTORY + list(extra_rows))
    importer.import_export(
        conn, training,
        training_sha256=importer.sha256_frame(training),
    )
    repositories.append_athlete_profile(
        conn, effective_from="2024-01-01", sessions_per_week_target=3
    )
    settings_profile.save(
        conn, set_values={"resolver.enabled": True},
        resolver_enable_confirmed=True, effective_from="2024-01-01",
    )
    if not constraint:
        return
    patterns = list(BLOCKED)
    if block_mains:
        patterns += ["squat", "hinge"]
    repositories.append_athlete_constraint(
        conn, kind="contraindication", region="shoulder", severity="hard_exclude",
        forbidden_patterns=patterns, since="2024-01-01",
    )


@pytest.fixture()
def conn():
    store = db.Store(":memory:")
    _seed(store.connection)
    try:
        yield store.connection
    finally:
        store.close()


@pytest.fixture()
def conn_with_knee_history():
    store = db.Store(":memory:")
    _seed(store.connection, extra_rows=tuple(KNEE_HISTORY))
    try:
        yield store.connection
    finally:
        store.close()


def test_availability_reports_each_blocked_session(conn):
    detail = schedule.availability(conn, DAY)
    assert set(detail) == set(schedule.SESSION_TYPES)
    assert not any(entry["available"] for entry in detail.values())
    assert all(entry["reason"] for entry in detail.values())
    # The lower-body mains are still eligible, so the scheduler falls back to them.
    assert detail["squat"]["main_lift_available"] is True
    assert detail["squat"]["modified_possible"] is True
    assert detail["bench_squat"]["main_lift_available"] is False
    assert schedule.next_session_type(conn, DAY) in {"squat", "hinge"}


def test_no_main_lift_still_raises_the_typed_error():
    store = db.Store(":memory:")
    try:
        _seed(store.connection, block_mains=True)
        detail = schedule.availability(store.connection, DAY)
        assert all(entry["main_lift_available"] is False for entry in detail.values())
        with pytest.raises(schedule.NoSessionAvailable) as raised:
            schedule.next_session_type(store.connection, DAY)
        assert "no session type is available" in str(raised.value)
        assert raised.value.reasons
    finally:
        store.close()


@pytest.mark.python_paths
def test_a_mild_flare_keeps_the_family_it_does_not_load_directly():
    """A level-1 reading removes direct loading, not the whole session.

    The shoulder's direct press blocks the bench support, the low back's direct hinge blocks
    the hinge main, and the squat (indirect low back) stays available for the mild back tier.
    """
    store = db.Store(":memory:")
    try:
        _seed(store.connection, constraint=False)
        for region in ("low_back", "core", "shoulder"):
            repositories.append_symptom(
                store.connection, logged_on=DAY, timing="pre_session",
                region=region, level=1,
            )
        detail = schedule.availability(store.connection, DAY)
        assert detail["squat"]["main_lift_available"] is True
        assert detail["squat"]["modified_possible"] is True
        assert detail["hinge"]["main_lift_available"] is False
        assert detail["bench_squat"]["main_lift_available"] is False
        assert schedule.next_session_type(store.connection, DAY) == "squat"
    finally:
        store.close()


@pytest.mark.python_paths
def test_a_full_flare_still_blocks_every_session():
    store = db.Store(":memory:")
    try:
        _seed(store.connection, constraint=False)
        for region in ("low_back", "core", "shoulder"):
            repositories.append_symptom(
                store.connection, logged_on=DAY, timing="pre_session",
                region=region, level=2,
            )
        with pytest.raises(schedule.NoSessionAvailable):
            schedule.next_session_type(store.connection, DAY)
    finally:
        store.close()


@pytest.mark.python_paths
def test_availability_reads_no_training_history(monkeypatch):
    """Availability must not build the whole-history rule context.

    Eligibility reads one dated field, the ramp week. Building a full RuleContext for each
    identity cost seconds on the production database whenever no session type was available,
    and that latency is what pushed the phone's 10 s longevity read over its budget.
    """
    store = db.Store(":memory:")
    try:
        _seed(store.connection, constraint=False)
        repositories.append_symptom(
            store.connection, logged_on=DAY, timing="pre_session",
            region="shoulder", level=3,
        )

        def _forbidden(*_args, **_kwargs):
            raise AssertionError("availability built a full RuleContext")

        monkeypatch.setattr(RuleContext, "from_store", classmethod(_forbidden))
        available = generator.available_session_types(store.connection, DAY)
        mains = generator.main_lift_availability(store.connection, DAY)
    finally:
        store.close()
    # The active injury still blocks every full session and leaves the lower-body mains.
    assert set(available) == set(schedule.SESSION_TYPES)
    assert not any(available.values())
    assert set(mains) == set(schedule.SESSION_TYPES)
    assert any(mains.values())


def test_main_lift_availability_reads_shared_inputs_once(monkeypatch):
    """The four identities share one catalogue and one injury snapshot.

    Loading the catalogue and computing the injury signal per identity parsed YAML and walked
    every symptom entry four times in the same request.
    """
    store = db.Store(":memory:")
    try:
        _seed(store.connection, constraint=False)
        repositories.append_symptom(
            store.connection, logged_on=DAY, timing="pre_session",
            region="shoulder", level=3,
        )
        calls = {"catalogue": 0, "injury": 0}
        original_catalogue = generator._collections_for
        original_compute = injury_signal.compute

        def _catalogue(store):
            calls["catalogue"] += 1
            return original_catalogue(store)

        def _compute(*args, **kwargs):
            calls["injury"] += 1
            return original_compute(*args, **kwargs)

        monkeypatch.setattr(generator, "_collections_for", _catalogue)
        monkeypatch.setattr(injury_signal, "compute", _compute)
        generator.main_lift_availability(store.connection, DAY)
    finally:
        store.close()
    assert calls == {"catalogue": 1, "injury": 1}


@pytest.mark.python_paths
def test_minimum_session_omits_the_blocked_support_slot(conn_with_knee_history):
    conn = conn_with_knee_history
    prescription = build_prescription(
        conn, for_date=DAY, session_type="squat",
        minimum_session=True, minimum_target_minutes=45, minimum_include_main=True,
    )
    note = prescription.notes["minimum_session"]
    modification = note["modification"]
    # The shoulder entry is a recorded hard constraint, not an active injury signal, so the
    # omission must not claim an injury. The neutral fallback still records the real cause.
    assert modification["cause"] == "constraint"
    assert modification["label"] == "Modified session"
    assert note.get("injury_modified") is not True
    assert "injury_modified" not in prescription.notes
    assert prescription.notes["modified_session"]["cause"] == "constraint"
    assert "bench_support" in {item["slot"] for item in modification["omitted_slots"]}
    assert "horizontal_push" in modification["omitted_required_patterns"]
    assert all(
        item["cause"] == "constraint" and "constraint" in item["reason"]
        for item in modification["omitted_slots"]
    )
    exercised = {item.exercise_id for item in prescription.items}
    taxonomy = exercises.taxonomy().entities
    assert any(
        (taxonomy.get(exercise_id) or {}).get("pattern") == "squat"
        for exercise_id in exercised
    )
    assert not exercised & {
        "bench_press_narrow", "bench_press_pause", "dumbbell_row",
    }


def test_requested_lower_body_session_degrades_and_keeps_the_main_lift(
    conn_with_knee_history,
):
    conn = conn_with_knee_history
    prescription = build_prescription(conn, for_date=DAY, session_type="squat")
    # A contraindication is a hard constraint, not an active injury reading: neutral label.
    note = prescription.notes["modified_session"]
    assert note["applied"] is True
    assert note["cause"] == "constraint"
    assert "bench_support" in {item["slot"] for item in note["omitted_slots"]}
    taxonomy = exercises.taxonomy().entities
    patterns = {
        (taxonomy.get(item.exercise_id) or {}).get("pattern")
        for item in prescription.items
    }
    assert "squat" in patterns


@pytest.mark.python_paths
def test_surviving_multi_pattern_slot_relaxes_an_unavailable_required_pattern():
    """A level-1 biceps reading excludes pull candidates but leaves the row slot alive.

    The squat template still covers horizontal_push and all other requirements; only
    horizontal_pull has no eligible candidate left. The session must build with that
    requirement recorded as relaxed, not fail because the slot survives on rear-delt work.
    """
    store = db.Store(":memory:")
    try:
        _seed(store.connection, constraint=False)
        repositories.append_symptom(
            store.connection, logged_on=DAY, timing="pre_session",
            region="biceps", level=1,
        )
        availability = schedule.availability(store.connection, DAY)
        assert availability["squat"]["available"] is True
        prescription = build_prescription(
            store.connection, for_date=DAY, session_type="squat",
        )
    finally:
        store.close()
    taxonomy = exercises.taxonomy().entities
    patterns = {
        (taxonomy.get(item.exercise_id) or {}).get("pattern")
        for item in prescription.items
    }
    assert "squat" in patterns
    assert "horizontal_pull" not in patterns
    assert prescription.notes["resolver"]["omitted_required_patterns"] == [
        "horizontal_pull"
    ]
    assert any(
        "horizontal_pull" in warning and "relaxed" in warning
        for warning in prescription.warnings
    )


@pytest.mark.python_paths
def test_an_active_injury_keeps_the_injury_modified_label():
    store = db.Store(":memory:")
    try:
        _seed(store.connection, constraint=False, extra_rows=tuple(KNEE_HISTORY))
        # A fresh level-3 shoulder reading makes the shoulder region active. That, not a
        # recorded hard constraint, is what may label the omission as injury-modified.
        repositories.append_symptom(
            store.connection, logged_on=DAY, timing="pre_session",
            region="shoulder", level=3,
        )
        prescription = build_prescription(
            store.connection, for_date=DAY, session_type="squat"
        )
    finally:
        store.close()
    note = prescription.notes["injury_modified"]
    assert note["cause"] == "injury"
    assert note["label"] == "Injury-modified session"
    assert "modified_session" not in prescription.notes
    assert note["omitted_slots"]
    assert all(item["cause"] == "injury" for item in note["omitted_slots"])


def test_omission_does_not_blame_an_injury_when_the_candidate_only_needs_confirmation():
    from dataclasses import replace

    from strength_coach.prescribe.resolver_settings import ResolverSettings

    store = db.Store(":memory:")
    try:
        settings = replace(
            ResolverSettings.load(store.connection, DAY),
            require_can_do=True, unrated_mode="confirm",
        )
    finally:
        store.close()
    taxonomy = exercises.taxonomy().entities
    # Without the injury the candidate is still only a suggestion (unrated, needs
    # confirmation), so the injury is not the cause of the empty slot.
    result = generator._omission_diagnostic(
        ["trap_bar_deadlift"], {"hinge"}, set(), {"trap_bar_deadlift"}, {},
        settings, taxonomy, {"active_injury": 1},
    )
    assert result["cause"] == "suitability"


@pytest.mark.python_paths
def test_requested_bench_session_falls_back_to_accessories(conn):
    prescription = build_prescription(conn, for_date=DAY, session_type="bench_squat")
    assert prescription.session_type == minimum_session.ACCESSORY_SESSION_TYPE
    note = prescription.notes["injury_modified"]
    assert note["fallback"] == "accessory_only"
    assert note["requested_session_type"] == "bench_squat"


def test_worker_maps_the_failure_to_a_named_code():
    exc = schedule.NoSessionAvailable(DAY, {"squat": "slot 'bench_support'"})
    code, message = ios_plan_worker._build_failure(exc)
    assert code == "no_session_available"
    assert "no session type is available" in message
    details = ios_plan_worker._build_failure_details(exc)
    assert details["reasons"] == {"squat": "slot 'bench_support'"}
    assert details["suggestions"] == list(schedule.NO_SESSION_SUGGESTIONS)
    assert ios_plan_worker._build_failure_details(RuntimeError("boom")) == {}


def test_resolver_preview_returns_409_with_reasons(tmp_path):
    path = tmp_path / "coach.db"
    store = db.Store(path)
    _seed(store.connection, block_mains=True)
    store.close()
    httpd = create_server(path, "127.0.0.1", 0)
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    with serving(httpd):
        request = urllib.request.Request(
            base + "/api/resolver/preview",
            data=json.dumps({"date": DAY, "session_type": "auto"}).encode(),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(request)
        body = json.loads(raised.value.read().decode())
        assert raised.value.code == 409
        assert body["code"] == "no_session_available"
        assert set(body["reasons"]) == set(schedule.SESSION_TYPES)
        assert body["suggestions"]
        raised.value.close()

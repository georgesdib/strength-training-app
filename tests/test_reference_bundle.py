"""Concurrency and invalidation contracts for the iOS reference bundle.

Two failure modes are covered here: a background build that spans a logical data change and
would publish a mixed snapshot as fresh, and a session-history change that moves what the
bundle derives without adding or removing a set. Both use a temporary database built from the
same fixture rows as the iOS workflow tests; nothing touches the owner data.
"""

from __future__ import annotations

import datetime
import time

from conftest import make_training

from strength_coach.store import db, importer
from strength_coach.utils import exercises
from strength_coach.web import reference_bundle
from strength_coach.web import server as web_server


def _wait_for_build(service, timeout=30.0):
    """Wait for a running build to finish, without starting another one."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        thread = service._thread
        if thread is None or not thread.is_alive():
            return
        time.sleep(0.01)
    raise AssertionError("the reference bundle build did not finish")


class _Signal:
    """A stand-in for the server signal whose logical revision the test moves."""

    def __init__(self):
        self.revision = "one"

    def __call__(self):
        # Same shape as server._reference_bundle_signal: identity, logical revision, config
        # digest, server date and the session-history component.
        return ("server-a", (self.revision,), "config-digest", "2026-01-01", self.revision)


def test_a_build_that_spans_a_data_change_is_discarded_and_retried(tmp_path):
    """Entries assembled from two data states must not be published as one fresh bundle."""
    path = tmp_path / "coach.db"
    db.Store(path).close()

    signal = _Signal()
    state = {"mutate_after_first_entry": False}

    def builder(conn, exercise_id, *, entities=None, session_ids=None):
        """Record the revision each entry was assembled from."""
        entry = {"exercise_id": exercise_id, "revision": signal.revision}
        if state["mutate_after_first_entry"]:
            # The data moves after the first entry, while the build still loops over the
            # remaining exercises, so the finished entries mix two revisions.
            state["mutate_after_first_entry"] = False
            signal.revision = "three"
        return entry

    service = reference_bundle.ReferenceBundleService(
        path, signal=signal, entry_builder=builder
    )
    assert service.wait_until_ready()
    # A bundle is published before its build thread returns; let that thread exit, or the next
    # `stale()` can see it alive and skip starting the build this test needs.
    _wait_for_build(service)
    first, first_state = service.snapshot()
    assert first_state == "ready"
    assert {entry["revision"] for entry in first["entries"].values()} == {"one"}
    first_as_of = service.etag()
    assert first_as_of is not None

    # The data moves, so the next request starts a build; that build spans a second move.
    signal.revision = "two"
    state["mutate_after_first_entry"] = True
    assert service.stale() is True
    _wait_for_build(service)

    # The build assembled entries from two revisions and must not be published as fresh.
    assert service.etag() == first_as_of, "the mixed build published a new bundle"
    assert {entry["revision"] for entry in service._entries.values()} == {"one"}
    assert service._state == "idle", "the next snapshot must start another build"

    # The old bundle is still served, marked stale; that request starts the retry.
    served, served_state = service.snapshot()
    assert served_state == "ready"
    assert served["stale"] is True
    assert {entry["revision"] for entry in served["entries"].values()} == {"one"}

    # The retry sees one revision throughout, so it publishes and stops being stale.
    _wait_for_build(service)
    rebuilt, rebuilt_state = service.snapshot()
    assert rebuilt_state == "ready"
    assert service.etag() != first_as_of
    assert rebuilt["stale"] is False
    assert {entry["revision"] for entry in rebuilt["entries"].values()} == {"three"}


def test_a_session_only_change_invalidates_the_bundle(tmp_path):
    """Voiding a session adds no set, but it removes sets from every derived history."""
    path = tmp_path / "coach.db"
    today = datetime.date.today().isoformat()
    rows = [
        {"Date": today, "Exercise": "Competition Squat", "Weight_Used": "140",
         "RIR": "2", "Reps_Done": "3"},
        {"Date": today, "Exercise": "Competition Bench Press", "Weight_Used": "100",
         "RIR": "2", "Reps_Done": "5"},
    ]
    training = make_training(rows)
    store = db.Store(path)
    importer.import_export(
        store.connection, training, training_sha256=importer.sha256_frame(training),
    )
    conn = store.connection
    session_id = str(conn.execute(
        "SELECT session_id FROM session ORDER BY occurred_on, session_id LIMIT 1"
    ).fetchone()[0])

    def builder(conn, exercise_id, *, entities=None, session_ids=None):
        """A cheap entry: the rebuild count is what this test observes."""
        return {"exercise_id": exercise_id}

    service = reference_bundle.ReferenceBundleService(
        path, signal=lambda: web_server._reference_bundle_signal(path),
        entry_builder=builder,
    )
    assert service.wait_until_ready()
    _wait_for_build(service)
    total = len(exercises.taxonomy().entities)
    assert service.last_rebuilt == total, "the first build assembles every entry"
    assert service.stale() is False

    before = web_server._reference_revision(conn)
    signal_before = web_server._reference_bundle_signal(path)
    exercise_id = next(iter(exercises.taxonomy().entities))
    fingerprint_before = reference_bundle._entry_fingerprint(
        conn, exercise_id, signal_before
    )

    stamp = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    conn.execute(
        "UPDATE session SET voided = 1, voided_at = ?, updated_at = ? WHERE session_id = ?",
        (stamp, stamp, session_id),
    )

    after = web_server._reference_revision(conn)
    signal_after = web_server._reference_bundle_signal(path)
    fingerprint_after = reference_bundle._entry_fingerprint(
        conn, exercise_id, signal_after
    )

    # No set was added or removed, so only the session component can have moved.
    assert after[:4] == before[:4]
    assert after != before
    assert after[5] != before[5]
    assert signal_after != signal_before
    assert fingerprint_after != fingerprint_before
    # The indices of the signal are a contract; the session component is appended at [4].
    assert signal_after[2] == signal_before[2]
    assert signal_after[3] == signal_before[3]
    assert signal_after[4] != signal_before[4]

    # The bundle is behind, and the rebuild it starts replaces every entry that moved.
    assert service.stale() is True
    store.close()
    _wait_for_build(service)
    service.snapshot()
    assert service.last_rebuilt == total
    assert service.stale() is False


def test_serve_warms_the_reference_bundle_at_startup(tmp_path, monkeypatch):
    """The web entry starts the build itself, before serving any phone request.

    A cold build can outlast the phone's retry window, so production starts it while the
    server boots; test servers built by create_server stay cold until a request.
    """
    events: list[str] = []

    class _Bundle:
        def start(self) -> None:
            events.append("bundle")

    class _Server:
        server_address = ("127.0.0.1", 0)
        reference_bundle = _Bundle()

        def serve_forever(self) -> None:
            events.append("serve")

        def server_close(self) -> None:
            events.append("close")

    monkeypatch.setattr(web_server, "create_server", lambda *a, **k: _Server())

    from strength_coach.scheduling import worker as job_worker
    monkeypatch.setattr(job_worker, "start_scheduler", lambda *a, **k: None)
    monkeypatch.setattr(job_worker, "stop_scheduler", lambda *a, **k: None)

    from strength_coach.intelligence.knowledge import allowlist, index
    monkeypatch.setattr(allowlist, "load_config", lambda: {})
    monkeypatch.setattr(index, "start_background_index", lambda config: None)

    web_server.serve(tmp_path / "coach.db", "127.0.0.1", 0)

    assert events[:2] == ["bundle", "serve"]


def test_serve_continues_when_the_reference_bundle_warm_start_fails(tmp_path, monkeypatch):
    """A startup warm-start failure must not stop the web server or the other jobs."""
    events: list[str] = []

    class _Bundle:
        def start(self) -> None:
            raise RuntimeError("warm start unavailable")

    class _Server:
        server_address = ("127.0.0.1", 0)
        reference_bundle = _Bundle()

        def serve_forever(self) -> None:
            events.append("serve")

        def server_close(self) -> None:
            pass

    monkeypatch.setattr(web_server, "create_server", lambda *a, **k: _Server())

    from strength_coach.scheduling import worker as job_worker
    monkeypatch.setattr(job_worker, "start_scheduler", lambda *a, **k: None)
    monkeypatch.setattr(job_worker, "stop_scheduler", lambda *a, **k: None)

    from strength_coach.intelligence.knowledge import allowlist, index
    monkeypatch.setattr(allowlist, "load_config", lambda: {})
    monkeypatch.setattr(index, "start_background_index", lambda config: None)

    web_server.serve(tmp_path / "coach.db", "127.0.0.1", 0)

    assert events == ["serve"]

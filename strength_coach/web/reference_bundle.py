"""The assembled exercise-reference bundle, built in the background.

The phone used to fetch detail and history per exercise: a few hundred round trips, and the same
work again when the same server was reached through another address. One bundle fixes the phone
side, but the build is expensive — the e1RM series is a pandas pass per exercise, measured at
about half a minute for the whole taxonomy — so it can never run inside a request.

This service owns that build. A request reads a snapshot; one background thread assembles it; a
bundle is served while a rebuild runs, because reference data from the last session is far more
useful than a spinner; and only entries whose own fingerprint moved are rebuilt.
"""

from __future__ import annotations

import datetime
import threading
import time

from strength_coach.store import db
from strength_coach.utils import exercises
from strength_coach.web import exercise_reference

BUNDLE_VERSION = "reference-bundle/v1"
RETRY_AFTER_SECONDS = 2.0


def _now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


class ReferenceBundleService:
    """One bundle per process, assembled in the background and served from memory."""

    def __init__(self, db_path, signal, *, entry_builder=exercise_reference.entry):
        self._db_path = db_path
        # The caller supplies what makes the whole bundle stale: server identity, data revision,
        # configuration digest and the server date (the e1RM window rolls at midnight).
        self._signal = signal
        self._build_entry = entry_builder
        self._lock = threading.Lock()
        self._entries: dict[str, dict] = {}
        self._fingerprints: dict[str, tuple] = {}
        self._server_id: str | None = None
        self._as_of: str | None = None
        self._signal_key: tuple | None = None
        self._state = "idle"
        self._error: str | None = None
        self._thread: threading.Thread | None = None
        # Diagnostic, and what the per-entry rebuild test observes.
        self.last_rebuilt = 0

    # -- request path -------------------------------------------------------------------
    def snapshot(self) -> tuple[dict | None, str]:
        """Return the bundle to serve (or None while building) and the service state.

        A stale or rebuilding service still serves its last bundle, marked `stale`, so nothing
        waits on a rebuild. Only the first build, when there is nothing to serve, makes the
        caller wait.
        """
        current = self._signal()
        with self._lock:
            building = self._thread is not None and self._thread.is_alive()
            stale = self._signal_key != current
            bundle = None
            if self._entries:
                bundle = {
                    "bundle_version": BUNDLE_VERSION,
                    "server_id": self._server_id or current[0],
                    "as_of": self._as_of,
                    "entries": dict(self._entries),
                    "stale": bool(stale or building or self._state == "failed"),
                }
            state = self._state
            error = self._error
        if (stale or state == "idle") and not building:
            self.start()
        if bundle is not None:
            return bundle, "ready"
        if state == "failed" and error:
            raise RuntimeError(error)
        return None, "building"

    # -- build path ---------------------------------------------------------------------
    def start(self) -> None:
        """Kick one build; a second call while one runs is a no-op."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._state = "building"
            self._thread = threading.Thread(
                target=self._build, name="reference-bundle", daemon=True
            )
            self._thread.start()

    def _build(self) -> None:
        try:
            store = db.Store(self._db_path)
            try:
                conn = store.connection
                signal = self._signal()
                entries: dict[str, dict] = {}
                fingerprints: dict[str, tuple] = {}
                rebuilt = 0
                for exercise_id in sorted(exercises.taxonomy().entities):
                    key = _entry_fingerprint(conn, exercise_id, signal)
                    with self._lock:
                        previous = self._entries.get(exercise_id)
                        previous_key = self._fingerprints.get(exercise_id)
                    if previous is not None and previous_key == key:
                        entries[exercise_id] = previous
                        fingerprints[exercise_id] = key
                        continue
                    built = self._build_entry(conn, exercise_id)
                    if built is None:
                        continue
                    entries[exercise_id] = built
                    fingerprints[exercise_id] = key
                    rebuilt += 1
                with self._lock:
                    self._entries = entries
                    self._fingerprints = fingerprints
                    self._server_id = signal[0]
                    self._signal_key = signal
                    self._as_of = _now_iso()
                    self._state = "ready"
                    self._error = None
                    self.last_rebuilt = rebuilt
            finally:
                store.close()
        except Exception as error:  # noqa: BLE001 - the state carries the message to the client
            with self._lock:
                self._state = "failed"
                self._error = str(error)

    # -- waiting ------------------------------------------------------------------------
    def wait_until_ready(self, timeout: float = 180.0) -> bool:
        """Block until a bundle exists; used by tests and by any caller that must not poll."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            bundle, _ = self.snapshot()
            if bundle is not None:
                return True
            time.sleep(0.05)
        return False


def _entry_fingerprint(conn, exercise_id: str, signal: tuple) -> tuple:
    """What makes one exercise's entry different: the global signal plus its own sets.

    Counting and taking the newest share of the exercise's sets is cheap with the exercise index
    and catches an added or corrected set; a removal appends a tombstone, which changes the newest
    set id and therefore also invalidates the entry.
    """
    row = conn.execute(
        "SELECT COUNT(*) AS n, MAX(created_at) AS newest, MAX(set_id) AS last_id "
        "FROM workout_set WHERE exercise_id = ?",
        (exercise_id,),
    ).fetchone()
    # Only the parts that change every entry belong here: the configuration digest and the server
    # date. The database revision is what triggers a rebuild pass, not what makes one entry
    # different from another, so a new set does not rebuild the other 143 exercises.
    return (
        signal[2],
        signal[3],
        int(row["n"] or 0),
        row["newest"],
        int(row["last_id"] or 0),
    )

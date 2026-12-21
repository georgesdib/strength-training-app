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

from strength_coach.features import strength_trend
from strength_coach.store import db, exercise_admin, exercise_notes
from strength_coach.utils import exercises
from strength_coach.web import exercise_reference

BUNDLE_VERSION = "reference-bundle/v1"
RETRY_AFTER_SECONDS = 2.0
# How long a failed build is left alone before another request may retry it.
FAILURE_COOLDOWN = 30.0


def _now_iso() -> str:
    # Milliseconds: two builds inside one second must still have distinct identities, or a delta
    # asked for the earlier one would be answered with the later build's position.
    return datetime.datetime.now().astimezone().isoformat(timespec="milliseconds")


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
        self._built_seq: dict[str, int] = {}
        self._sequence = 0
        self._as_of_sequence: dict[str, int] = {}
        self._known_ids: set[str] = set()
        self._server_id: str | None = None
        self._as_of: str | None = None
        self._signal_key: tuple | None = None
        self._state = "idle"
        self._error: str | None = None
        self._failed_at = 0.0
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
            failed_at = self._failed_at
        cooling = (
            state == "failed" and time.monotonic() - failed_at < FAILURE_COOLDOWN
        )
        if (stale or state == "idle") and not building and not cooling:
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
                # The signal the entries are assembled from, captured before the first read.
                # Element 1 is the logical data revision (counts and session metadata), never
                # file metadata: the builder's own writes move the WAL, not the logical state.
                signal = self._signal()
                entries: dict[str, dict] = {}
                fingerprints: dict[str, tuple] = {}
                built_seq: dict[str, int] = {}
                sequence = self._sequence + 1
                rebuilt = 0
                # One catalogue read for the whole build: parsing it per entry was the
                # difference between seconds and minutes on the server hardware.
                entities = exercise_admin.catalog()["entities"]
                # And one session read: every series filters the same allowed sessions, and
                # loading that frame per exercise was most of the remaining build time.
                window_end = datetime.date.today()
                window_start = window_end - datetime.timedelta(days=365)
                session_ids = strength_trend.allowed_session_ids(
                    conn, window_start.isoformat(), window_end.isoformat(),
                    include_deloads=False,
                )
                for exercise_id in sorted(exercises.taxonomy().entities):
                    key = _entry_fingerprint(conn, exercise_id, signal)
                    with self._lock:
                        previous = self._entries.get(exercise_id)
                        previous_key = self._fingerprints.get(exercise_id)
                    if previous is not None and previous_key == key:
                        entries[exercise_id] = previous
                        fingerprints[exercise_id] = key
                        with self._lock:
                            built_seq[exercise_id] = self._built_seq.get(
                                exercise_id, 0
                            )
                        continue
                    built = self._build_entry(
                        conn, exercise_id, entities=entities, session_ids=session_ids
                    )
                    if built is None:
                        continue
                    entries[exercise_id] = built
                    fingerprints[exercise_id] = key
                    built_seq[exercise_id] = sequence
                    rebuilt += 1
            finally:
                store.close()
            # Read the signal again only after the store is closed, so the builder's own
            # checkpoint cannot move it. The file revision would change on every build for a
            # reason that is not data, so the publish decision rests on the logical revision:
            # if it moved while the entries were assembled, they mix two data states.
            closing = self._signal()
            with self._lock:
                if closing[1] != signal[1]:
                    # Discard: a mixed snapshot must not be published as fresh. The previous
                    # bundle stays, its old signal key stays (so it is served stale), and the
                    # idle state makes the next snapshot/stale() call start another build.
                    # With no previous bundle this is also the retry the first build needs.
                    self._state = "idle"
                    self._error = None
                    return
                self._entries = entries
                self._fingerprints = fingerprints
                self._built_seq = built_seq
                self._sequence = sequence
                self._known_ids |= set(entries)
                self._server_id = signal[0]
                # The pre-build signal, not the one read after closing: if the configuration
                # digest or the server date moved during the build the entries are old and the
                # next request must rebuild them rather than mark them fresh.
                self._signal_key = signal
                self._as_of = _now_iso()
                self._as_of_sequence[self._as_of] = sequence
                # Keep the mapping small: a delta older than this is served in full.
                if len(self._as_of_sequence) > 32:
                    oldest = next(iter(self._as_of_sequence))
                    self._as_of_sequence.pop(oldest, None)
                self._state = "ready"
                self._error = None
                self.last_rebuilt = rebuilt
        except Exception as error:  # noqa: BLE001 - the state carries the message to the client
            with self._lock:
                self._state = "failed"
                self._error = str(error)
                self._failed_at = time.monotonic()

    def stale(self) -> bool:
        """Whether the served bundle is behind its data, starting a rebuild when it is.

        A conditional read must never be answered 304 while the bundle is behind: the phone
        would keep its old copy forever, because its next request would be answered 304 again.
        """
        current = self._signal()
        with self._lock:
            building = self._thread is not None and self._thread.is_alive()
            behind = self._signal_key != current
            cooling = (
                self._state == "failed"
                and time.monotonic() - self._failed_at < FAILURE_COOLDOWN
            )
        if behind and not building and not cooling:
            self.start()
        return behind or building

    def etag(self) -> str | None:
        """The served bundle address, used for a cheap 304 on an unchanged bundle."""
        with self._lock:
            return self._as_of

    def delta(self, since: str) -> dict | None:
        """Only the entries rebuilt after the bundle the caller names, plus ids that left.

        The response names the served bundle's own `as_of`, not a fresh timestamp. That token is
        the identity the caller now holds, it is already registered against the sequence this
        delta represents, and the next request may send it as `since` or as `If-None-Match`.
        A fresh token was registered nowhere, so the following refresh fell back to the whole
        bundle and could not even be answered with a 304 (2026-12-16 review).

        None when that as_of is not one the server still remembers, so the caller serves the
        whole bundle rather than guessing.
        """
        with self._lock:
            sequence = self._as_of_sequence.get(since)
            if sequence is None:
                return None
            entries = dict(self._entries)
            built = dict(self._built_seq)
            server_id = self._server_id
            as_of = self._as_of
            known = set(self._known_ids)
        changed = {
            key: value for key, value in entries.items()
            if built.get(key, 0) > sequence
        }
        return {
            "bundle_version": BUNDLE_VERSION,
            "server_id": server_id,
            "as_of": as_of,
            "delta": True,
            "entries": changed,
            "removed": sorted(known - set(entries)),
        }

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

    The signal indices are a contract with the caller that supplies it: [2] is the configuration
    digest and [3] the server date (the e1RM window rolls at midnight). [4] is the session
    metadata revision, so voiding a session or changing its flags/date rebuilds the entries whose
    history drops or gains sets even though no workout_set row was added. That rebuild is the
    whole bundle, which is correct — a session change can affect every exercise trained in it —
    and rare enough not to matter.

    The exercise's own note is included here, not as a global signal component, so editing one
    setup note rebuilds only that exercise's entry. The global note digest in the signal starts
    the rebuild pass; this key decides which entries actually move.
    """
    row = conn.execute(
        "SELECT COUNT(*) AS n, MAX(created_at) AS newest, MAX(set_id) AS last_id "
        "FROM workout_set WHERE exercise_id = ?",
        (exercise_id,),
    ).fetchone()
    # Only the parts that change every entry belong here: the configuration digest and the server
    # date. The database revision is what triggers a rebuild pass, not what makes one entry
    # different from another, so a new set does not rebuild the other 143 exercises. The
    # session revision is the exception: it gates which sets the history may read at all, so a
    # session change invalidates every entry rather than one.
    return (
        signal[2],
        signal[3],
        signal[4],
        int(row["n"] or 0),
        row["newest"],
        int(row["last_id"] or 0),
        exercise_notes.entry_key(conn, exercise_id),
    )

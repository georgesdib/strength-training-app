"""Per-exercise setup notes shared by the web UI and the iPhone client.

Notes are athlete-entered setup reminders (a rack pin, seat height, attachment) rather than
training configuration or a training decision. This module owns their validation and durable
storage in ``exercise_note``. The reference bundle reads the note for an exercise so the phone
can show it offline.
"""

from __future__ import annotations

import datetime
import hashlib

from strength_coach.store import db
from strength_coach.utils import exercises

# One setup note is a few lines; the bound stops a runaway client from storing an unbounded
# payload while leaving room for meaningful instructions.
MAX_NOTE_LENGTH = 2000


def normalize_note(value: object) -> str:
    """Validate and trim one note value; an empty result means clear the note.

    Leading and trailing whitespace is not meaningful, but internal newlines are preserved so
    the note can contain a short list of setup steps.
    """
    if not isinstance(value, str):
        raise ValueError("note must be a string")
    text = value.strip()
    if len(text) > MAX_NOTE_LENGTH:
        raise ValueError(f"note must be at most {MAX_NOTE_LENGTH} characters")
    return text


def get(conn, exercise_id: str) -> str:
    """The current note for one exercise, or the empty string when it has none."""
    row = conn.execute(
        "SELECT note FROM exercise_note WHERE exercise_id = ?",
        (str(exercise_id),),
    ).fetchone()
    return str(row[0]) if row is not None else ""


def all_notes(conn) -> dict[str, str]:
    """Every stored note keyed by exercise id, for list endpoints and caches."""
    return {
        str(row[0]): str(row[1])
        for row in conn.execute(
            "SELECT exercise_id, note FROM exercise_note ORDER BY exercise_id"
        )
    }


def set_note(
    conn,
    exercise_id: str,
    value: object,
    *,
    device_id: str | None = None,
    now: datetime.datetime | None = None,
) -> dict:
    """Replace or clear one exercise's note and return the stored value.

    ``LookupError`` names an exercise id the taxonomy does not contain. The write is atomic
    so a concurrent reader sees either the old note or the new one.
    """
    exercise_id = str(exercise_id)
    if exercise_id not in exercises.taxonomy().entities:
        raise LookupError(f"unknown exercise: {exercise_id}")
    note = normalize_note(value)
    stamp = (now or datetime.datetime.now(datetime.UTC)).astimezone(datetime.UTC)
    stamp = stamp.isoformat(timespec="milliseconds")
    with db.transaction(conn):
        if note:
            conn.execute(
                "INSERT INTO exercise_note (exercise_id, note, updated_at, updated_by_device_id) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(exercise_id) DO UPDATE SET "
                "note = excluded.note, updated_at = excluded.updated_at, "
                "updated_by_device_id = excluded.updated_by_device_id",
                (exercise_id, note, stamp, device_id),
            )
        else:
            conn.execute(
                "DELETE FROM exercise_note WHERE exercise_id = ?", (exercise_id,)
            )
    return {
        "exercise_id": exercise_id,
        "note": note,
        "updated_at": stamp if note else None,
    }


def revision(conn) -> str:
    """A digest of every stored note, so the reference bundle notices note changes.

    The note table is small; hashing its contents once per reference-bundle request keeps
    setup-note edits out of the training configuration digest while still invalidating the
    cached phone library.
    """
    digest = hashlib.sha256()
    for row in conn.execute(
        "SELECT exercise_id, note, updated_at FROM exercise_note ORDER BY exercise_id"
    ):
        digest.update(str(row[0]).encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(row[1]).encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(row[2]).encode("utf-8"))
        digest.update(b"|")
    return digest.hexdigest()


def entry_key(conn, exercise_id: str) -> tuple[str, str]:
    """What makes one exercise's reference entry differ when its note changes.

    The bundle rebuilds only entries whose own fingerprint moved, so the per-exercise note
    identity belongs in the entry fingerprint rather than the global revision alone.
    """
    row = conn.execute(
        "SELECT note, updated_at FROM exercise_note WHERE exercise_id = ?",
        (str(exercise_id),),
    ).fetchone()
    return (str(row[0]), str(row[1])) if row is not None else ("", "")

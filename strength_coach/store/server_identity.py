"""The server's own identity, stable across the addresses it is reached through.

The iOS client keys its exercise caches on this id rather than on a URL: the home address and the
remote address serve the same data, and keying on the address made them look like two servers.
"""

from __future__ import annotations

import datetime
import uuid

from strength_coach.store import db


def server_id(conn) -> str:
    """Return this database's identity, minting it once on first use."""
    row = conn.execute("SELECT id FROM server_identity LIMIT 1").fetchone()
    if row is not None:
        return str(row["id"])
    candidate = str(uuid.uuid4())
    with db.transaction(conn):
        conn.execute(
            "INSERT OR IGNORE INTO server_identity (id, created_at) VALUES (?, ?)",
            (candidate, datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")),
        )
    row = conn.execute("SELECT id FROM server_identity LIMIT 1").fetchone()
    return str(row["id"])

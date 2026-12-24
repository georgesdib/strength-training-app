"""Persistence helpers for R7 plan requests and Phase 2 idempotency receipts.

The HTTP/service layer owns the training decisions. This module only writes and reads the plan
request row and the receipt table; it never imports features or prescribe modules, so it stays at
the store layer.

R7 splits the old "issued plan" into a request lifecycle (`status`) and a liveness axis
(`consumed_at`/`superseded_at`). Every conditional write below is deliberate: the dispatcher and
the request handler can race, and a guarded UPDATE is how a superseded request is stopped from
publishing a plan (https://github.com/georgesdib/strength-app/blob/main/docs/contracts/IOS-R7-CONTRACT.md §4.4).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import uuid
from typing import Any

from strength_coach.store.db import transaction

RECEIPT_REPLAY_HEADER = "Idempotent-Replay"
# Optional preserved-replay context: the phone pairing device id that captured the work
# before a credential wipe. It travels outside the JSON body so idempotency request hashes
# stay stable, and it is not a credential (a revoked bearer token still cannot authenticate).
PRESERVED_PAIRING_HEADER = "X-Preserved-Pairing"
PRESERVED_PAIRING_MAX_LENGTH = 64

STATUS_QUEUED = "queued"
STATUS_BUILDING = "building"
STATUS_READY = "ready"
STATUS_ERROR = "error"
STATUS_SKIPPED = "skipped"


class IOSWorkflowError(Exception):
    """A contract-level workflow failure with its HTTP status and optional details."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        fields: dict[str, str] | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.fields = fields or {}
        self.details = details or {}


def now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def iso(value: dt.datetime) -> str:
    return value.isoformat(timespec="seconds")


def now_iso() -> str:
    return iso(now())


def add_days(value: dt.datetime, days: int) -> dt.datetime:
    return value + dt.timedelta(days=days)


def normalize_operation_id(value: object) -> str:
    """Require a UUID Idempotency-Key and normalize it for the composite primary key."""
    try:
        parsed = uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        raise ValueError("Idempotency-Key must be a UUID") from None
    return str(parsed).lower()


def request_hash(body: dict[str, Any]) -> str:
    """Stable hash of the parsed body; whitespace-only retries hash the same."""
    canonical = json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), default=str)


def _loads(value: Any) -> Any:
    if value in (None, ""):
        return None
    return json.loads(value)


# --- request lifecycle -----------------------------------------------------


def pairing_device_id(conn, device_id: str) -> str:
    """The phone that scopes a pairing's plan.

    A phone is its own pairing; a watch belongs to the phone that minted it. A device with no
    parent (or an unknown one) falls back to itself so a legacy token still reads its own plan.
    """
    row = conn.execute(
        "SELECT kind, parent_device_id FROM ios_device WHERE device_id = ?",
        (str(device_id),),
    ).fetchone()
    if row is not None and row["kind"] == "watch" and row["parent_device_id"]:
        return str(row["parent_device_id"])
    return str(device_id)


def resolve_preserved_pairing(conn, raw: object) -> str | None:
    """Validate an optional X-Preserved-Pairing header value against this server's devices.

    Absent or blank means no preserved context, so every strict rule (pairing match, live
    origin, device-scoped receipts) keeps applying. A non-blank value must name an existing
    phone pairing on this server; revoked pairings are allowed because replaying work preserved
    across a credential wipe is the whole point. Unknown ids and watch ids (a watch is not a
    pairing) are rejected with the additive `preserved_pairing_unknown` code so the client can
    keep the work as a visible conflict instead of retrying forever.
    """
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise IOSWorkflowError(
            400, "preserved_pairing_unknown",
            "the preserved pairing header must name a device",
            fields={PRESERVED_PAIRING_HEADER: "unknown pairing"},
        )
    value = raw.strip()
    if not value:
        return None
    row = None
    if len(value) <= PRESERVED_PAIRING_MAX_LENGTH:
        row = conn.execute(
            "SELECT kind FROM ios_device WHERE device_id = ?", (value,)
        ).fetchone()
    if row is None or row["kind"] != "phone":
        raise IOSWorkflowError(
            400, "preserved_pairing_unknown",
            "the preserved pairing is not known to this server",
            fields={PRESERVED_PAIRING_HEADER: "unknown pairing"},
        )
    return value


def preserved_pairing_lineage(conn, pairing_device_id: str) -> list[str]:
    """Every device id that belongs to one pairing: the phone first, then its watches.

    Revoked devices stay in the lineage, so a receipt recorded before the wipe (or by the old
    watch) is still found after the phone re-pairs.
    """
    rows = conn.execute(
        "SELECT device_id FROM ios_device "
        "WHERE device_id = ? OR parent_device_id = ? "
        "ORDER BY CASE WHEN device_id = ? THEN 0 ELSE 1 END, created_at, device_id",
        (str(pairing_device_id), str(pairing_device_id), str(pairing_device_id)),
    ).fetchall()
    return [str(row["device_id"]) for row in rows]


def enqueue_plan_request(
    conn,
    *,
    issued_plan_id: str,
    execution_id: str,
    device_id: str,
    pairing_device_id: str,
    for_date: str,
    requested_session_type: str,
    settings: dict[str, Any],
    build_inputs: dict[str, Any],
    readiness_json: str,
    created_at: str,
    request_expires_at: str,
    validity_fingerprint: str | None = None,
    plan_origin: str = "requested",
) -> None:
    """Supersede the device's live row and insert this request atomically.

    Supersession is a timestamp, not a status rewrite: a row that is already building keeps
    its status so the dispatcher's guarded publish can tell that its result is stale. A queued
    row superseded here is terminalised by the dispatcher's stale sweep.
    """
    with transaction(conn):
        # Include an expired-but-never-started row so the partial unique index is clear.
        # One live row per pairing: either device's request replaces the previous one.
        conn.execute(
            "UPDATE ios_issued_plan SET superseded_at = ? "
            "WHERE pairing_device_id = ? "
            "  AND consumed_at IS NULL AND superseded_at IS NULL",
            (created_at, pairing_device_id),
        )
        conn.execute(
            "INSERT INTO ios_issued_plan "
            "(issued_plan_id, execution_id, device_id, status, requested_session_type, "
            " session_type, settings_json, build_inputs_json, prescription_id, for_date, "
            " plan_json, readiness_json, created_at, building_started_at, "
            " ready_at, finished_at, error_code, error_message, request_expires_at, "
            " plan_expires_at, consumed_at, superseded_at, workout_id, pairing_device_id, "
            " validity_fingerprint, plan_origin) "
            "VALUES (?, ?, ?, 'queued', ?, NULL, ?, ?, NULL, ?, NULL, ?, ?, NULL, NULL, "
            "        NULL, NULL, NULL, ?, NULL, NULL, NULL, NULL, ?, ?, ?)",
            (
                issued_plan_id, execution_id, device_id, requested_session_type,
                _json(settings), _json(build_inputs), for_date, readiness_json,
                created_at, request_expires_at, pairing_device_id,
                validity_fingerprint, plan_origin,
            ),
        )


def issue_replacement_plan(
    conn,
    *,
    supersedes_issued_plan_id: str,
    device_id: str,
    pairing_device_id: str,
    requested_session_type: str,
    session_type: str,
    settings: dict[str, Any],
    build_inputs: dict[str, Any],
    for_date: str,
    plan_json: str,
    readiness_json: str,
    ready_at: str,
    request_expires_at: str,
    plan_expires_at: str,
    load_catalogue_json: str | None,
    validity_fingerprint: str | None,
) -> dict[str, str]:
    """Replace one live issued plan with an already-built ready replacement.

    The supersession and insert are one transaction. Returning a new ``issued_plan_id`` and
    ``execution_id`` keeps the old plan's offline start refused as superseded rather than
    silently starting a different plan than the phone showed.
    """
    issued_plan_id = uuid.uuid4().hex
    execution_id = str(uuid.uuid4())
    with transaction(conn):
        cursor = conn.execute(
            "UPDATE ios_issued_plan SET superseded_at = ? "
            "WHERE issued_plan_id = ? AND status = 'ready' "
            "  AND consumed_at IS NULL AND superseded_at IS NULL",
            (ready_at, str(supersedes_issued_plan_id)),
        )
        if int(cursor.rowcount) != 1:
            raise ValueError(
                "the issued plan is no longer live; reload and try again"
            )
        conn.execute(
            "UPDATE ios_issued_plan SET superseded_at = ? "
            "WHERE pairing_device_id = ? AND consumed_at IS NULL "
            "  AND superseded_at IS NULL",
            (ready_at, pairing_device_id),
        )
        conn.execute(
            "INSERT INTO ios_issued_plan "
            "(issued_plan_id, execution_id, device_id, status, requested_session_type, "
            " session_type, settings_json, build_inputs_json, prescription_id, for_date, "
            " plan_json, readiness_json, created_at, building_started_at, ready_at, "
            " finished_at, error_code, error_message, request_expires_at, plan_expires_at, "
            " consumed_at, superseded_at, workout_id, pairing_device_id, "
            " error_details_json, load_catalogue_json, validity_fingerprint, plan_origin) "
            "VALUES (?, ?, ?, 'ready', ?, ?, ?, ?, NULL, ?, ?, ?, ?, NULL, ?, ?, NULL, "
            "        NULL, ?, ?, NULL, NULL, NULL, ?, NULL, ?, ?, 'requested')",
            (
                issued_plan_id, execution_id, device_id, requested_session_type,
                session_type, _json(settings), _json(build_inputs), for_date,
                plan_json, readiness_json, ready_at, ready_at, ready_at,
                request_expires_at, plan_expires_at, pairing_device_id,
                load_catalogue_json, validity_fingerprint,
            ),
        )
    return {"issued_plan_id": issued_plan_id, "execution_id": execution_id}


def issue_ready_plan(
    conn,
    *,
    device_id: str,
    pairing_device_id: str,
    requested_session_type: str,
    session_type: str,
    settings: dict[str, Any],
    build_inputs: dict[str, Any],
    for_date: str,
    plan_json: str,
    readiness_json: str,
    ready_at: str,
    request_expires_at: str,
    plan_expires_at: str,
    load_catalogue_json: str | None,
    validity_fingerprint: str | None,
) -> dict[str, str]:
    """Publish one already-built plan as the pairing's live ready plan.

    Used by the web Prescribe path so a web-generated plan is the same shared object the
    phone sees. Any prior live plan for the pairing is superseded in the same transaction.
    """
    issued_plan_id = uuid.uuid4().hex
    execution_id = str(uuid.uuid4())
    with transaction(conn):
        conn.execute(
            "UPDATE ios_issued_plan SET superseded_at = ? "
            "WHERE pairing_device_id = ? AND consumed_at IS NULL "
            "  AND superseded_at IS NULL",
            (ready_at, pairing_device_id),
        )
        conn.execute(
            "INSERT INTO ios_issued_plan "
            "(issued_plan_id, execution_id, device_id, status, requested_session_type, "
            " session_type, settings_json, build_inputs_json, prescription_id, for_date, "
            " plan_json, readiness_json, created_at, building_started_at, ready_at, "
            " finished_at, error_code, error_message, request_expires_at, plan_expires_at, "
            " consumed_at, superseded_at, workout_id, pairing_device_id, "
            " error_details_json, load_catalogue_json, validity_fingerprint, plan_origin) "
            "VALUES (?, ?, ?, 'ready', ?, ?, ?, ?, NULL, ?, ?, ?, ?, NULL, ?, ?, NULL, "
            "        NULL, ?, ?, NULL, NULL, NULL, ?, NULL, ?, ?, 'requested')",
            (
                issued_plan_id, execution_id, device_id, requested_session_type,
                session_type, _json(settings), _json(build_inputs), for_date,
                plan_json, readiness_json, ready_at, ready_at, ready_at,
                request_expires_at, plan_expires_at, pairing_device_id,
                load_catalogue_json, validity_fingerprint,
            ),
        )
    return {"issued_plan_id": issued_plan_id, "execution_id": execution_id}


def discard_plan(conn, issued_plan_id: str, *, at_iso: str) -> dict[str, Any]:
    """Retire one live issued plan without issuing a replacement.

    The row stays as audit history. A ready plan disappears from ``current_plan`` (the phone's
    next ``plans/current`` read returns ``none``) and any stale start is refused as superseded;
    a queued/building row is terminalised as skipped so the worker cannot publish it later.
    """
    with transaction(conn):
        row = conn.execute(
            "SELECT status, consumed_at, superseded_at FROM ios_issued_plan "
            "WHERE issued_plan_id = ?",
            (str(issued_plan_id),),
        ).fetchone()
        if row is None:
            return {"outcome": "not_found", "issued_plan_id": str(issued_plan_id)}
        if row["consumed_at"] is not None:
            return {
                "outcome": "consumed",
                "issued_plan_id": str(issued_plan_id),
                "consumed_at": row["consumed_at"],
            }
        if row["superseded_at"] is not None:
            return {
                "outcome": "already_superseded",
                "issued_plan_id": str(issued_plan_id),
                "superseded_at": row["superseded_at"],
            }
        if str(row["status"]) in {"queued", "building"}:
            conn.execute(
                "UPDATE ios_issued_plan SET status = 'skipped', finished_at = ?, "
                "       error_code = 'superseded', error_message = 'discarded from the web UI', "
                "       superseded_at = ? "
                "WHERE issued_plan_id = ? AND consumed_at IS NULL AND superseded_at IS NULL",
                (at_iso, at_iso, str(issued_plan_id)),
            )
        else:
            conn.execute(
                "UPDATE ios_issued_plan SET superseded_at = ? "
                "WHERE issued_plan_id = ? AND consumed_at IS NULL AND superseded_at IS NULL",
                (at_iso, str(issued_plan_id)),
            )
    return {
        "outcome": "discarded",
        "issued_plan_id": str(issued_plan_id),
        "discarded_at": at_iso,
    }


def current_plan(conn, pairing_device_id: str):
    """The pairing's live row, visible to the phone and its active watch."""
    row = conn.execute(
        "SELECT * FROM ios_issued_plan "
        "WHERE pairing_device_id = ? "
        "  AND consumed_at IS NULL AND superseded_at IS NULL "
        "ORDER BY created_at DESC LIMIT 1",
        (str(pairing_device_id),),
    ).fetchone()
    return dict(row) if row is not None else None


def active_phone_pairings(conn) -> list[str]:
    """Device ids of every non-revoked phone pairing, oldest first.

    Pre-generation ensures a plan per active pairing; watches share their phone's plan
    and revoked pairings must never receive a new one.
    """
    rows = conn.execute(
        "SELECT device_id FROM ios_device "
        "WHERE kind = 'phone' AND revoked_at IS NULL "
        "ORDER BY created_at, device_id"
    ).fetchall()
    return [str(row["device_id"]) for row in rows]


def primary_phone_pairing(conn) -> str | None:
    """The most recently seen active phone pairing, or None when no phone is paired.

    The web UI presents one shared live plan; with one paired phone this is that pairing.
    Older unrevoked pairings remain visible in the Phone plan view but do not steal the
    web generation target.
    """
    row = conn.execute(
        "SELECT device_id FROM ios_device "
        "WHERE kind = 'phone' AND revoked_at IS NULL "
        "ORDER BY COALESCE(last_seen_at, '') DESC, created_at DESC, device_id DESC "
        "LIMIT 1"
    ).fetchone()
    return str(row["device_id"]) if row is not None else None


def consumed_plan_for_date(conn, pairing_device_id: str, for_date: str) -> bool:
    """True when the pairing already started a plan for ``for_date``.

    Pre-generation must not issue a second plan for a day whose plan was consumed;
    ``current_plan`` alone cannot see that because consumed rows are not live.
    """
    row = conn.execute(
        "SELECT 1 FROM ios_issued_plan "
        "WHERE pairing_device_id = ? AND for_date = ? AND consumed_at IS NOT NULL "
        "LIMIT 1",
        (str(pairing_device_id), str(for_date)),
    ).fetchone()
    return row is not None


def supersede_plans_for_pairing(conn, pairing_device_id: str, at_iso: str) -> int:
    """Retire the pairing's live plan when the pairing itself is revoked."""
    cursor = conn.execute(
        "UPDATE ios_issued_plan SET superseded_at = ? "
        "WHERE pairing_device_id = ? AND consumed_at IS NULL AND superseded_at IS NULL",
        (at_iso, str(pairing_device_id)),
    )
    return int(cursor.rowcount)


def get_plan(conn, issued_plan_id: str, device_id: str):
    """One plan by id for an authenticated caller.

    The start handler enforces that the caller is the execution target; this lookup does not
    filter by pairing because a plan now belongs to the pairing rather than a target device,
    than a misleading 404.
    """
    del device_id
    row = conn.execute(
        "SELECT * FROM ios_issued_plan WHERE issued_plan_id = ?",
        (str(issued_plan_id),),
    ).fetchone()
    return dict(row) if row is not None else None


def superseded_only_by_revocation(conn, row) -> bool:
    """True when a plan was retired only because its own pairing was revoked.

    Revoking a phone supersedes its live plan (`ios_devices.revoke_device`) at the revocation
    instant; preserved replay may still start that plan. A plan retired by a newer request may
    not. Rowid (insertion order) tells the two apart even when timestamps share a second, and
    the revocation timestamp is the supersession timestamp when revocation was the cause.
    """
    superseded_at = row["superseded_at"]
    if not superseded_at:
        return False
    newer = conn.execute(
        "SELECT 1 FROM ios_issued_plan "
        "WHERE pairing_device_id = ? "
        "  AND rowid > (SELECT rowid FROM ios_issued_plan WHERE issued_plan_id = ?) "
        "LIMIT 1",
        (row["pairing_device_id"], row["issued_plan_id"]),
    ).fetchone()
    if newer is not None:
        return False
    revoked = conn.execute(
        "SELECT revoked_at FROM ios_device WHERE device_id = ?",
        (row["pairing_device_id"],),
    ).fetchone()
    return bool(
        revoked is not None
        and revoked["revoked_at"] is not None
        and str(revoked["revoked_at"]) == str(superseded_at)
    )


def workout_plan_pairing(conn, workout_id: str) -> str | None:
    """The pairing that issued the plan linked to a workout, or None when there is none.

    A manually recovered workout is never linked from its plan row (recovery must not
    consume or mutate the refused plan), so it resolves through
    `recovered_from_issued_plan_id` when that plan row still exists. The
    plan_not_found recovery has no row to resolve and returns None.
    """
    row = conn.execute(
        "SELECT pairing_device_id FROM ios_issued_plan WHERE workout_id = ? "
        "ORDER BY created_at DESC, issued_plan_id DESC LIMIT 1",
        (str(workout_id),),
    ).fetchone()
    if row is not None:
        return str(row["pairing_device_id"])
    row = conn.execute(
        "SELECT p.pairing_device_id FROM workout_session w "
        "JOIN ios_issued_plan p "
        "  ON p.issued_plan_id = w.recovered_from_issued_plan_id "
        "WHERE w.workout_id = ? AND w.provenance = 'manual_recovery' LIMIT 1",
        (str(workout_id),),
    ).fetchone()
    return str(row["pairing_device_id"]) if row is not None else None


def select_next_request(conn, at_iso: str):
    """Oldest eligible queued request, or None. FIFO; this deployment has one device."""
    row = conn.execute(
        "SELECT * FROM ios_issued_plan "
        "WHERE status = 'queued' AND consumed_at IS NULL AND superseded_at IS NULL "
        "  AND request_expires_at > ? "
        "ORDER BY created_at, issued_plan_id LIMIT 1",
        (at_iso,),
    ).fetchone()
    return dict(row) if row is not None else None


def is_eligible(conn, issued_plan_id: str, at_iso: str) -> str | None:
    """Re-read one request; return an ineligibility reason, or None when it may be built.

    The dispatcher calls this before the CPU slot and again immediately before the build,
    because the slot can take minutes. The reason values are the `error_code` written when the
    request is terminalised.
    """
    row = conn.execute(
        "SELECT status, consumed_at, superseded_at, request_expires_at FROM ios_issued_plan "
        "WHERE issued_plan_id = ?",
        (str(issued_plan_id),),
    ).fetchone()
    if row is None:
        return "missing"
    if row["consumed_at"] is not None:
        return "consumed"
    if row["superseded_at"] is not None:
        return "superseded"
    if row["status"] != STATUS_QUEUED:
        return "not_queued"
    if str(row["request_expires_at"]) <= at_iso:
        return "expired"
    return None


def claim_request(conn, issued_plan_id: str, at_iso: str) -> int:
    """Move queued -> building. Zero rows means someone else won or it stopped being eligible."""
    cursor = conn.execute(
        "UPDATE ios_issued_plan SET status = 'building', building_started_at = ? "
        "WHERE issued_plan_id = ? AND status = 'queued' AND superseded_at IS NULL "
        "  AND consumed_at IS NULL",
        (at_iso, str(issued_plan_id)),
    )
    return int(cursor.rowcount)


def publish_plan(
    conn,
    *,
    issued_plan_id: str,
    plan_json: str,
    resolved_session_type: str,
    ready_at: str,
    plan_expires_at: str,
    load_catalogue_json: str | None = None,
    validity_fingerprint: str | None = None,
) -> int:
    """building -> ready, only while the request is still live.

    Zero rows means it was superseded, expired before the build finished, or terminalised while
    building: the caller must discard the plan. Expiry is part of the publish condition so a slow
    build can never publish a plan whose request deadline has already passed.
    """
    cursor = conn.execute(
        "UPDATE ios_issued_plan SET status = 'ready', plan_json = ?, session_type = ?, "
        "       ready_at = ?, plan_expires_at = ?, finished_at = ?, load_catalogue_json = ?, "
        "       validity_fingerprint = COALESCE(?, validity_fingerprint) "
        "WHERE issued_plan_id = ? AND status = 'building' AND superseded_at IS NULL "
        "  AND consumed_at IS NULL AND request_expires_at > ?",
        (plan_json, resolved_session_type, ready_at, plan_expires_at, ready_at,
         load_catalogue_json, validity_fingerprint, str(issued_plan_id), ready_at),
    )
    return int(cursor.rowcount)


def fail_request(
    conn,
    issued_plan_id: str,
    *,
    at_iso: str,
    error_code: str,
    error_message: str,
    error_details: dict[str, Any] | None = None,
    status: str = STATUS_ERROR,
) -> int:
    """Terminalise a queued or building request with a reason. Never overwrites a ready row.

    `error_details` carries structured, owner-safe recovery facts (per-session reasons and
    suggestions) so the polling client can offer a real next step instead of only a message.
    """
    cursor = conn.execute(
        "UPDATE ios_issued_plan SET status = ?, error_code = ?, error_message = ?, "
        "       error_details_json = ?, finished_at = ? "
        "WHERE issued_plan_id = ? AND status IN ('queued', 'building')",
        (
            status, error_code, error_message,
            _json(error_details) if error_details else None,
            at_iso, str(issued_plan_id),
        ),
    )
    return int(cursor.rowcount)


def terminalise_stale(conn, at_iso: str) -> int:
    """Lifecycle hygiene: a queued or building row past its deadline is skipped.

    These rows are invisible to the selection query, so without this sweep they would sit at
    `queued`/`building` forever and look like work in progress in the database. A building row
    past its deadline is a stuck or expired build; publishing re-checks the deadline too.
    """
    cursor = conn.execute(
        "UPDATE ios_issued_plan "
        "SET status = 'skipped', finished_at = ?, "
        "    error_code = CASE WHEN superseded_at IS NOT NULL THEN 'superseded' "
        "                      ELSE 'expired' END, "
        "    error_message = CASE WHEN superseded_at IS NOT NULL "
        "                         THEN 'a newer request replaced this one' "
        "                         ELSE 'the request was not built before its deadline' END "
        "WHERE status IN ('queued', 'building') "
        "  AND (superseded_at IS NOT NULL OR request_expires_at <= ?)",
        (at_iso, at_iso),
    )
    return int(cursor.rowcount)


def reset_interrupted(conn) -> int:
    """Return building rows to queued after a restart.

    Nothing is published before the guarded publish, and the build has no side effects, so a
    build interrupted by a process death can simply run again. Marking it an error would
    manufacture a failure for a request that can still succeed.
    """
    cursor = conn.execute(
        "UPDATE ios_issued_plan SET status = 'queued', building_started_at = NULL "
        "WHERE status = 'building'"
    )
    return int(cursor.rowcount)


def consume_plan(
    conn,
    issued_plan_id: str,
    workout_id: str,
    consumed_at: str,
    *,
    prescription_id: str | None = None,
    allow_superseded_at: str | None = None,
) -> int:
    """Link a started workout. `prescription_id` is written only for a post-R7 preview.

    `allow_superseded_at` is set only for preserved replay of a plan retired solely by
    revoking its pairing: the write still requires that exact supersession timestamp, so a
    concurrent newer plan can never be overwritten. Every ordinary start keeps the
    superseded_at IS NULL guard.
    """
    sql = (
        "UPDATE ios_issued_plan SET consumed_at = ?, workout_id = ?, "
        "       prescription_id = COALESCE(?, prescription_id) "
        "WHERE issued_plan_id = ? AND consumed_at IS NULL"
    )
    params: list[Any] = [
        consumed_at, workout_id, prescription_id, str(issued_plan_id)
    ]
    if allow_superseded_at is None:
        sql += " AND superseded_at IS NULL"
    else:
        sql += " AND (superseded_at IS NULL OR superseded_at = ?)"
        params.append(str(allow_superseded_at))
    cursor = conn.execute(sql, tuple(params))
    return int(cursor.rowcount)


def _column(row, name: str):
    try:
        return row[name]
    except (KeyError, IndexError):
        return None


def load_settings(row) -> dict[str, Any]:
    data = _loads(_column(row, "settings_json"))
    return data if isinstance(data, dict) else {}


def load_build_inputs(row) -> dict[str, Any]:
    data = _loads(_column(row, "build_inputs_json"))
    return data if isinstance(data, dict) else {}


# --- receipts --------------------------------------------------------------


def get_receipt(conn, device_id: str, operation_id: str):
    """Fetch a live receipt; an expired receipt is treated exactly as absent.

    Pruning is opportunistic, so expiry must not depend on another mutation having run.
    """
    row = conn.execute(
        "SELECT * FROM ios_operation_receipt "
        "WHERE device_id = ? AND operation_id = ? AND expires_at > ?",
        (str(device_id), str(operation_id), now_iso()),
    ).fetchone()
    return dict(row) if row is not None else None


def receipt_devices(conn, current_device_id: str, preserved_pairing: str | None) -> list[str]:
    """Receipt keys an operation may resolve to, highest priority first.

    The current device is always first, so an ordinary request behaves exactly as before and a
    current-device receipt wins if several exist. A preserved request also resolves the old
    pairing phone and its watches, so a replay after one or more re-pairings finds a receipt
    recorded under any earlier device in the preserved lineage.
    """
    order = [str(current_device_id)]
    if preserved_pairing:
        for device_id in preserved_pairing_lineage(conn, preserved_pairing):
            if device_id not in order:
                order.append(device_id)
    return order


def receipt_store_devices(current_device_id: str, preserved_pairing: str | None) -> list[str]:
    """Where a committed response is recorded.

    Always the current device (the committer), plus the preserved pairing when a preserved
    request commits, so a later re-pairing that still names the original old pairing resolves
    the receipt instead of executing the operation again.
    """
    order = [str(current_device_id)]
    if preserved_pairing and str(preserved_pairing) not in order:
        order.append(str(preserved_pairing))
    return order


def find_receipt(conn, device_ids: list[str], operation_id: str):
    """Resolve one operation receipt across ordered device ids; the first match wins."""
    for device_id in device_ids:
        row = get_receipt(conn, device_id, operation_id)
        if row is not None:
            return row
    return None


def store_receipt(
    conn,
    *,
    device_id: str,
    operation_id: str,
    route: str,
    digest: str,
    status: int,
    payload: Any,
    created_at: str,
    expires_at: str,
) -> None:
    """Store one successful response; callers must pass 2xx only."""
    # An expired receipt is treated as absent by get_receipt, so re-executing the operation
    # must replace that stale row rather than collide with its primary key.
    conn.execute(
        "DELETE FROM ios_operation_receipt "
        "WHERE device_id = ? AND operation_id = ? AND expires_at <= ?",
        (str(device_id), str(operation_id), created_at),
    )
    conn.execute(
        "INSERT INTO ios_operation_receipt "
        "(device_id, operation_id, route, request_hash, response_status, "
        " response_json, created_at, expires_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            str(device_id), str(operation_id), str(route), str(digest), int(status),
            json.dumps(payload, separators=(",", ":"), default=str),
            created_at, expires_at,
        ),
    )


def prune_receipts(conn, before_iso: str) -> int:
    cursor = conn.execute(
        "DELETE FROM ios_operation_receipt WHERE expires_at < ?", (before_iso,)
    )
    return int(cursor.rowcount)

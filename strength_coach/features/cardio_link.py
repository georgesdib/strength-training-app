"""Link imported workouts to training sessions, and report what cannot be linked.

Two tiers, both recorded on the link itself:

* interval overlap — a session with a measured interval (watch-recorded sessions only) is compared
  with each workout's interval; Jaccard >= 0.90 links, 0.60-0.90 queues, below that is not a candidate;
* day containment — a session with no interval matches a strength workout on the same day in the
  server's zone, and links only when that day holds exactly one session and one strength workout.

Linking never creates, edits or voids a session, and a later run never modifies an existing link.
Corrections are explicit: --unlink, then --link. The operator entry point remains
`tools/cardio_link.py`; the scheduler and the web write paths call this module directly.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from strength_coach.store import cardio, db

BAND_VERSION = "link_v1"
AUTO_OVERLAP = 0.90
QUEUE_OVERLAP = 0.60
SERVER_ZONE = "Europe/London"
STRENGTH_TYPES = (
    "HKWorkoutActivityTypeTraditionalStrengthTraining",
    "HKWorkoutActivityTypeFunctionalStrengthTraining",
)

#: A poison workout is isolated, backed off (60s, 5m, 30m, 2h) and quarantined on the fifth
#: failure instead of retrying forever.
ATTEMPT_MAX = 5
ATTEMPT_BACKOFF_SECONDS = (60, 300, 1800, 7200)


@dataclass(frozen=True)
class Candidate:
    """One candidate strength session considered for linking to a cardio workout."""

    workout_id: str
    workout_key: str
    session_id: str
    method: str
    overlap: float | None


@dataclass(frozen=True)
class Deferred:
    """A cardio-to-session link deferred until additional matching evidence exists."""

    workout_id: str
    workout_key: str
    reason: str
    session_id: str | None = None


def _local_date(utc_iso: str) -> str:
    """Server-zone date for an instant. Sessions are dated in this zone, so matching uses it."""
    return dt.datetime.fromisoformat(utc_iso).astimezone(ZoneInfo(SERVER_ZONE)).date().isoformat()


def _utc_now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def _next_retry(attempt: int) -> str | None:
    if attempt >= ATTEMPT_MAX:
        return None
    delay = ATTEMPT_BACKOFF_SECONDS[min(attempt - 1, len(ATTEMPT_BACKOFF_SECONDS) - 1)]
    return (dt.datetime.now(dt.UTC) + dt.timedelta(seconds=delay)).isoformat(timespec="seconds")


def _blocked_workouts(conn, at_iso: str) -> set[str]:
    """Workouts whose link attempt is quarantined or still backing off."""
    rows = conn.execute(
        "SELECT external_workout_id FROM cardio_link_attempt "
        "WHERE quarantine = 1 OR (next_retry_at IS NOT NULL AND next_retry_at > ?)",
        (at_iso,),
    ).fetchall()
    return {str(row["external_workout_id"]) for row in rows}


def _record_failure(conn, workout_id: str, error: str) -> None:
    """Count one failed link attempt, schedule its backoff, or quarantine it."""
    with db.transaction(conn):
        row = conn.execute(
            "SELECT attempts FROM cardio_link_attempt WHERE external_workout_id = ?",
            (workout_id,),
        ).fetchone()
        attempts = (int(row["attempts"]) if row is not None else 0) + 1
        next_retry = _next_retry(attempts)
        conn.execute(
            "INSERT INTO cardio_link_attempt "
            "(external_workout_id, attempts, next_retry_at, quarantine, last_error, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(external_workout_id) DO UPDATE SET "
            "attempts = excluded.attempts, next_retry_at = excluded.next_retry_at, "
            "quarantine = excluded.quarantine, last_error = excluded.last_error, "
            "updated_at = excluded.updated_at",
            (
                workout_id, attempts, next_retry, 1 if next_retry is None else 0,
                str(error)[:500], _utc_now(),
            ),
        )


def _clear_failure(conn, workout_id: str) -> None:
    with db.transaction(conn):
        conn.execute(
            "DELETE FROM cardio_link_attempt WHERE external_workout_id = ?",
            (workout_id,),
        )


def earliest_retry_at(conn) -> dt.datetime | None:
    """Earliest future retry among non-quarantined failed workouts, if any.

    The scheduler uses this as the job's follow-up time; it does not retry the job-level
    row itself for a poison workout that is still inside its backoff window.
    """
    row = conn.execute(
        "SELECT MIN(next_retry_at) AS next FROM cardio_link_attempt "
        "WHERE quarantine = 0 AND next_retry_at IS NOT NULL"
    ).fetchone()
    if row is None or row["next"] is None:
        return None
    parsed = dt.datetime.fromisoformat(str(row["next"]))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=dt.UTC)


def _overlap(a_start: str, a_end: str, b_start: str, b_end: str) -> float:
    a0, a1 = dt.datetime.fromisoformat(a_start), dt.datetime.fromisoformat(a_end)
    b0, b1 = dt.datetime.fromisoformat(b_start), dt.datetime.fromisoformat(b_end)
    intersection = max(0.0, (min(a1, b1) - max(a0, b0)).total_seconds())
    union = max((max(a1, b1) - min(a0, b0)).total_seconds(), 1.0)
    return intersection / union


def _sessions(conn) -> list[dict]:
    return [dict(row) for row in conn.execute("SELECT * FROM session WHERE voided = 0")]


def _session_intervals(conn) -> dict[str, tuple[str, str]]:
    rows = conn.execute(
        """
        SELECT s.session_id, w.started_at, w.ended_at
        FROM session s
        JOIN workout_session w ON w.workout_id = s.workout_id
        WHERE s.voided = 0 AND w.ended_at IS NOT NULL AND w.status = 'completed'
        """
    ).fetchall()
    return {row["session_id"]: (row["started_at"], row["ended_at"]) for row in rows}


def _workouts(conn) -> list[dict]:
    return [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM external_workout ORDER BY started_at, rowid"
        )
    ]


def _linked_workouts(conn) -> set[str]:
    linked = set()
    for workout in _workouts(conn):
        if cardio.active_link(conn, workout["external_workout_id"]) is not None:
            linked.add(workout["external_workout_id"])
    return linked


def _classify_workout(
    workout: dict,
    *,
    strength: list[dict],
    sessions_by_date: dict[str, list[str]],
    measured_by_date: dict[str, list[str]],
    intervals: dict[str, tuple[str, str]],
    linked: set[str],
    used_sessions: set[str],
) -> Candidate | Deferred:
    """Classify one unlinked strength workout without mutating shared state."""
    key = cardio.key_text(workout["external_key"])
    workout_id = workout["external_workout_id"]

    # Tier A — any session with a measured interval.
    best: tuple[float, str] | None = None
    for session_id, (start, end) in intervals.items():
        if session_id in used_sessions:
            continue
        ratio = _overlap(start, end, workout["started_at"], workout["ended_at"])
        if best is None or ratio > best[0]:
            best = (ratio, session_id)
    if best is not None and best[0] >= QUEUE_OVERLAP:
        ratio, session_id = best
        if ratio >= AUTO_OVERLAP:
            return Candidate(workout_id, key, session_id, "interval_overlap", ratio)
        return Deferred(
            workout_id,
            key,
            f"interval overlap {ratio:.2f} is below the auto threshold",
            session_id,
        )

    # Tier B — day containment, unique on both sides. A low interval overlap falls through
    # here rather than being rejected: the workout may still be the only one on that day.
    day = _local_date(workout["started_at"])
    same_day_sessions = sessions_by_date.get(day, [])
    measured_today = measured_by_date.get(day, [])
    if best is not None and best[0] > 0 and not same_day_sessions:
        return Deferred(
            workout_id,
            key,
            f"closest interval overlap {best[0]:.2f} is below {QUEUE_OVERLAP}",
            best[1],
        )
    if measured_today and not same_day_sessions:
        return Deferred(
            workout_id,
            key,
            f"{day} holds only a measured session with no overlap",
            measured_today[0],
        )
    same_day_workouts = [
        w
        for w in strength
        if w["external_workout_id"] not in linked and _local_date(w["started_at"]) == day
    ]
    if not same_day_sessions:
        return Deferred(workout_id, key, f"no session on {day}")
    if len(same_day_sessions) > 1:
        return Deferred(workout_id, key, f"{len(same_day_sessions)} sessions on {day}")
    if len(same_day_workouts) > 1:
        return Deferred(
            workout_id, key, f"{len(same_day_workouts)} strength workouts on {day}"
        )
    return Candidate(workout_id, key, same_day_sessions[0], "day_containment", None)


def evaluate(conn) -> tuple[list[Candidate], list[Deferred]]:
    """Classify every unlinked strength workout into an auto-link or a deferred reason."""
    sessions = _sessions(conn)
    intervals: dict[str, tuple[str, str]] = {}
    for session_id, (start, end) in _session_intervals(conn).items():
        try:
            dt.datetime.fromisoformat(start)
            dt.datetime.fromisoformat(end)
        except (TypeError, ValueError):
            continue
        intervals[session_id] = (start, end)
    # A session with a measured interval is decided by tier A only: using its date as well would let
    # day containment claim a workout that the interval says is a different session.
    sessions_by_date: dict[str, list[str]] = {}
    measured_by_date: dict[str, list[str]] = {}
    for session in sessions:
        if session["session_id"] in intervals:
            measured_by_date.setdefault(str(session["occurred_on"]), []).append(
                session["session_id"]
            )
            continue
        sessions_by_date.setdefault(str(session["occurred_on"]), []).append(session["session_id"])

    linked = _linked_workouts(conn) | cardio.hidden_workout_ids(conn)
    now_iso = _utc_now()
    blocked = _blocked_workouts(conn, now_iso)
    used_sessions = set()
    candidates: list[Candidate] = []
    deferred: list[Deferred] = []

    strength: list[dict] = []
    for workout in _workouts(conn):
        if workout["activity_type"] not in STRENGTH_TYPES:
            continue
        try:
            _local_date(workout["started_at"])
            _local_date(workout["ended_at"])
        except (TypeError, ValueError) as exc:
            _record_failure(conn, workout["external_workout_id"], str(exc))
            deferred.append(Deferred(
                workout["external_workout_id"],
                cardio.key_text(workout["external_key"]),
                f"invalid workout interval: {exc}",
            ))
            continue
        strength.append(workout)

    for workout in strength:
        workout_id = workout["external_workout_id"]
        if workout_id in linked or workout_id in blocked:
            continue
        try:
            outcome = _classify_workout(
                workout,
                strength=strength,
                sessions_by_date=sessions_by_date,
                measured_by_date=measured_by_date,
                intervals=intervals,
                linked=linked,
                used_sessions=used_sessions,
            )
        except Exception as exc:
            _record_failure(conn, workout_id, str(exc))
            deferred.append(Deferred(
                workout_id,
                cardio.key_text(workout["external_key"]),
                f"evaluation failed: {exc}",
            ))
            continue
        if isinstance(outcome, Candidate):
            used_sessions.add(outcome.session_id)
            candidates.append(outcome)
        else:
            deferred.append(outcome)

    return candidates, deferred


def write_links(conn, candidates: list[Candidate]) -> int:
    written = 0
    for candidate in candidates:
        try:
            with db.transaction(conn):
                cardio.link_workout(
                    conn,
                    external_workout_id=candidate.workout_id,
                    session_id=candidate.session_id,
                    method=candidate.method,
                    band_version=BAND_VERSION,
                    confidence=candidate.overlap,
                )
        except Exception as exc:
            # A concurrent linker may have made the same decision first. That is not a
            # poison candidate: do not count it as a failed attempt against the workout.
            current = cardio.active_link(conn, candidate.workout_id)
            if current is not None and str(current["session_id"]) == candidate.session_id:
                _clear_failure(conn, candidate.workout_id)
                continue
            # One poison candidate must not roll back every healthy link in the batch.
            _record_failure(conn, candidate.workout_id, str(exc))
            continue
        _clear_failure(conn, candidate.workout_id)
        written += 1
    return written


def _report(conn, candidates: list[Candidate], deferred: list[Deferred]) -> dict:
    by_method: dict[str, int] = {}
    for row in conn.execute(
        """
        SELECT method, COUNT(*) n FROM workout_link WHERE action = 'link' GROUP BY method
        """
    ):
        by_method[row["method"]] = row["n"]
    active = sum(1 for w in _workouts(conn) if cardio.active_link(conn, w["external_workout_id"]))
    attempts = conn.execute(
        "SELECT COALESCE(SUM(CASE WHEN quarantine = 1 THEN 1 ELSE 0 END), 0) AS quarantined, "
        "       COALESCE(SUM(CASE WHEN quarantine = 0 THEN 1 ELSE 0 END), 0) AS retrying "
        "FROM cardio_link_attempt"
    ).fetchone()
    return {
        "band_version": BAND_VERSION,
        "server_zone": SERVER_ZONE,
        "auto_linkable": len(candidates),
        "active_links": active,
        "link_events_by_method": by_method,
        "queue": [f.__dict__ for f in deferred],
        "queue_size": len(deferred),
        "link_attempts_retrying": int(attempts["retrying"]),
        "link_attempts_quarantined": int(attempts["quarantined"]),
        "workouts": conn.execute("SELECT COUNT(*) FROM external_workout").fetchone()[0],
        "sessions": conn.execute(
            "SELECT COUNT(*) FROM session WHERE voided = 0"
        ).fetchone()[0],
    }


def _resolve_key(conn, key_hex: str) -> dict:
    try:
        key = bytes.fromhex(key_hex)
    except ValueError as exc:
        raise SystemExit(f"workout key must be hex: {key_hex!r}") from exc
    workout = cardio.get_workout(conn, key)
    if workout is None:
        raise SystemExit(f"no workout with key {key_hex}")
    return workout


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--dry-run", action="store_true", help="report only; write nothing")
    parser.add_argument("--apply", action="store_true", help="append link events")
    parser.add_argument("--report", action="store_true", help="link and queue counts only")
    parser.add_argument(
        "--retry", action="store_true",
        help="clear all link backoff/quarantine state before this run",
    )
    parser.add_argument("--link", metavar="WORKOUT_KEY=SESSION_ID")
    parser.add_argument("--unlink", metavar="WORKOUT_KEY")
    args = parser.parse_args(argv)

    conn = db.connect(args.db)
    try:
        if args.link:
            key_text, _, session_id = args.link.partition("=")
            workout = _resolve_key(conn, key_text)
            link = cardio.link_workout(
                conn,
                external_workout_id=workout["external_workout_id"],
                session_id=session_id,
                method="manual",
                band_version=BAND_VERSION,
            )
            print(json.dumps({"linked": link["link_id"], "method": "manual"}))
            return 0
        if args.unlink:
            workout = _resolve_key(conn, args.unlink)
            event = cardio.unlink_workout(conn, external_workout_id=workout["external_workout_id"])
            print(json.dumps({"unlinked": event["supersedes_id"]}))
            return 0

        if args.retry and not (args.report or args.dry_run or args.apply):
            parser.error("--retry needs --report, --dry-run or --apply")
        if args.retry:
            with db.transaction(conn):
                conn.execute("DELETE FROM cardio_link_attempt")
        candidates, deferred = evaluate(conn)
        if args.report:
            print(json.dumps(_report(conn, candidates, deferred), indent=2, sort_keys=True))
            return 0
        if args.dry_run:
            payload = _report(conn, candidates, deferred)
            payload["would_link"] = [
                {**c.__dict__, "overlap": c.overlap} for c in candidates
            ]
            print(json.dumps(payload, indent=2, sort_keys=True))
            return 0
        if args.apply:
            written = write_links(conn, candidates)
            payload = _report(conn, candidates, deferred)
            payload["linked_now"] = written
            print(json.dumps(payload, indent=2, sort_keys=True))
            return 1 if deferred else 0
        parser.error("choose --dry-run, --apply, --report, --link or --unlink")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

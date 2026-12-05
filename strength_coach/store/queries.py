"""Read helpers for the rules layer.

`repositories` is deliberately write-only; this module is the read side, so an accidental
UPDATE cannot slip in among the queries.

`clean_sets` returns a frame shaped like the cleaner's output, not like the table: callers
above the store expect the domain vocabulary (`date`, `rir_class`, `flags` joined by ";").
Reconstructing those from the stored columns is safe because:

* `rir_class` is a pure function of `rir` (`domain.rir.classify` is the single definition);
* `total_load_kg` equals `load_kg` for every row where an e1RM is applicable, because
  `features.derived.e1rm_applicable` rejects bodyweight-typed entities, whose "added" basis
  is the only case where total mass differs.
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

import pandas as pd

from strength_coach.domain import rir as rir_mod
from strength_coach.store import healthkit_readiness, hrv_recovery
from strength_coach.utils import readiness as readiness_utils

_SET_COLUMNS = {
    "set_id": "set_id",
    "session_id": "session_id",
    "occurred_on": "date",
    "exercise_id": "exercise_id",
    "raw_exercise": "raw_exercise",
    "load_kg": "load_kg",
    "load_basis": "load_basis",
    "external_load_kg": "external_load_kg",
    "reps": "reps",
    "reps_unit": "reps_unit",
    "rir": "rir",
    "rir_source": "rir_source",
    "velocity_mps": "velocity_mps",
    "velocity_present": "velocity_present",
    "rom_mm": "rom_mm",
    "tut_s": "tut_s",
    "form_score": "form_score",
    "tonnage_kg": "tonnage_kg",
    "is_working_set": "is_working_set",
    "flags": "flags",
    "source_row": "source_row",
}


class _CleanSetsSnapshot:
    """Lazy, request-scoped clean-set frame cache.

    The resolver evaluates four complete assignments, and every evaluator path asks for the
    same history frames. Caching inside an explicit generation scope avoids repeating those
    queries without creating a long-lived cache that could go stale between requests.
    """

    def __init__(self, conn) -> None:
        self.conn = conn
        self._frames: dict[tuple, pd.DataFrame] = {}
        self._revision = self._current_revision()

    def _current_revision(self) -> tuple[int, int]:
        row = self.conn.execute("PRAGMA data_version").fetchone()
        return int(self.conn.total_changes), int(row[0])

    def _refresh(self) -> None:
        revision = self._current_revision()
        if revision != self._revision:
            # Any write from this or another connection invalidates every frame. The
            # resolver path is read-only, but this keeps the snapshot correct if that changes.
            self._frames.clear()
            self._revision = revision

    def get(self, key: tuple) -> pd.DataFrame | None:
        self._refresh()
        return self._frames.get(key)

    def put(self, key: tuple, frame: pd.DataFrame) -> None:
        self._refresh()
        self._frames[key] = frame


_CLEAN_SETS_SNAPSHOT = ContextVar("clean_sets_snapshot", default=None)


@contextmanager
def clean_sets_snapshot(conn):
    """Share clean-set reads across one deterministic generation build.

    resolver.build_resolved evaluates four complete assignments; each evaluator reads the
    same history repeatedly. The snapshot is scoped to that build and invalidated by SQLite's
    data version/write count, so it cannot become a stale cross-request cache. Callers receive
    deep copies because the cached frame is shared and pandas frames are mutable.
    """
    token = _CLEAN_SETS_SNAPSHOT.set(_CleanSetsSnapshot(conn))
    try:
        yield
    finally:
        _CLEAN_SETS_SNAPSHOT.reset(token)


def clean_sets(
    conn,
    *,
    start: str | None = None,
    end: str | None = None,
    exercise_ids: Iterable[str] | None = None,
) -> pd.DataFrame:
    """Every clean set in [start, end], in the cleaner's domain shape.

    Inside clean_sets_snapshot, identical filters are queried once and returned as defensive
    copies. Outside it, behaviour is unchanged.
    """
    ids = None if exercise_ids is None else tuple(str(item) for item in exercise_ids)
    snapshot = _CLEAN_SETS_SNAPSHOT.get()
    if snapshot is None or snapshot.conn is not conn:
        return _clean_sets_query(conn, start=start, end=end, exercise_ids=ids)
    key = (start, end, ids)
    frame = snapshot.get(key)
    if frame is None:
        frame = _clean_sets_query(conn, start=start, end=end, exercise_ids=ids)
        snapshot.put(key, frame)
    return frame.copy(deep=True)


def session_clean_sets(conn, session_id: str) -> list[dict]:
    """Current leaf actual sets for one session, in performed order.

    History corrections insert a superseding row and tombstone the old one, so the leaf row is
    the authoritative performed set. Adherence for a completed workout must read these rows,
    not the live workout_set draft, or a later correction would be ignored.
    """
    rows = conn.execute(
        "SELECT s.* FROM clean_set s WHERE s.session_id = ? AND s.voided = 0 "
        "AND NOT EXISTS (SELECT 1 FROM clean_set child "
        "WHERE child.supersedes_id = s.set_id) "
        "ORDER BY COALESCE(s.raw_id, s.set_id), s.set_id",
        (str(session_id),),
    ).fetchall()
    return [dict(row) for row in rows]


def session_vbt_overrides(conn, session_id: str) -> dict[int, dict]:
    """Latest set-mean VBT override per set for one session.

    Only `rep_index IS NULL` overrides replace the set mean; per-rep overrides remain rep
    detail. The append-only chain is resolved by `override_id`, not by wall-clock text.
    """
    rows = conn.execute(
        "SELECT o.set_id, o.velocity_mps, o.source, o.override_id "
        "FROM vbt_override o WHERE o.session_id = ? AND o.rep_index IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM vbt_override child "
        "WHERE child.supersedes_id = o.override_id) "
        "ORDER BY o.override_id DESC",
        (str(session_id),),
    ).fetchall()
    latest: dict[int, dict] = {}
    for row in rows:
        latest.setdefault(int(row["set_id"]), dict(row))
    return latest


def _clean_sets_query(
    conn,
    *,
    start: str | None = None,
    end: str | None = None,
    exercise_ids: tuple[str, ...] | None = None,
) -> pd.DataFrame:
    """Build one clean-set frame; keep the cache wrapper above free of SQL details."""
    sql = (
        "SELECT s.set_id, s.session_id, s.occurred_on, s.exercise_id, s.raw_exercise,"
        " s.load_kg, s.load_basis, s.external_load_kg, s.reps, s.reps_unit, s.rir,"
        " s.rir_source, s.velocity_mps AS stored_velocity, s.velocity_present, s.rom_mm, s.tut_s,"
        " (SELECT o.velocity_mps FROM vbt_override o"
        "   WHERE o.set_id = s.set_id AND o.rep_index IS NULL"
        "   AND NOT EXISTS (SELECT 1 FROM vbt_override c WHERE c.supersedes_id = o.override_id)"
        "   ORDER BY o.override_id DESC LIMIT 1) AS override_velocity,"
        " (SELECT AVG(v) FROM ("
        "   SELECT v FROM ("
        "     SELECT r.rep_index AS idx, r.velocity_mps AS v, 0 AS pri"
        "       FROM clean_rep r WHERE r.clean_set_id = s.set_id"
        "     UNION ALL"
        "     SELECT o.rep_index AS idx, o.velocity_mps AS v, 1 AS pri"
        "       FROM vbt_override o"
        "       WHERE o.set_id = s.set_id AND o.rep_index IS NOT NULL"
        "         AND NOT EXISTS (SELECT 1 FROM vbt_override c"
        "                         WHERE c.supersedes_id = o.override_id)"
        "   ) GROUP BY idx HAVING pri = MAX(pri)"
        " )) AS rep_velocity,"
        " s.form_score, s.tonnage_kg, s.is_working_set, s.flags, r.source_row"
        " FROM clean_set s JOIN raw_row r ON r.raw_id = s.raw_id"
        " JOIN session sess ON sess.session_id = s.session_id"
        " WHERE s.voided = 0 AND sess.voided = 0 AND NOT EXISTS ("
        "SELECT 1 FROM clean_set child WHERE child.supersedes_id = s.set_id)"
    )
    params: list[object] = []
    clauses: list[str] = []
    if start is not None:
        clauses.append("s.occurred_on >= ?")
        params.append(start)
    if end is not None:
        clauses.append("s.occurred_on <= ?")
        params.append(end)
    if exercise_ids is not None:
        if not exercise_ids:
            return pd.DataFrame(columns=list(_SET_COLUMNS.values()) + ["rir_class", "total_load_kg"])
        clauses.append("s.exercise_id IN (" + ", ".join("?" for _ in exercise_ids) + ")")
        params.extend(exercise_ids)
    if clauses:
        sql += " AND " + " AND ".join(clauses)
    sql += " ORDER BY s.occurred_on, s.set_id"

    rows = [dict(row) for row in conn.execute(sql, params)]
    if not rows:
        return pd.DataFrame(columns=list(_SET_COLUMNS.values()) + ["rir_class", "total_load_kg"])

    frame = pd.DataFrame(rows).rename(columns=_SET_COLUMNS)
    frame["date"] = pd.to_datetime(frame["date"])
    frame["set_id"] = frame["set_id"].astype(int)
    frame["is_working_set"] = frame["is_working_set"].astype(bool)
    frame = _effective_velocity(frame)
    frame["rir_class"] = frame["rir"].map(lambda value: rir_mod.classify(value).klass)
    frame["total_load_kg"] = frame["load_kg"]
    frame["flags"] = frame["flags"].map(_flags_to_ingest_form)
    frame["source_row"] = frame["source_row"].astype(int)
    return frame


def _effective_velocity(frame: pd.DataFrame) -> pd.DataFrame:
    """One velocity truth per set: override > stored mean > mean of the per-rep rows.

    A set whose only velocity is a per-rep series used to read as "no velocity" because
    `velocity_present` was derived from the set mean alone. The per-rep mean is the same
    quantity the device exports, so deriving it here keeps those sets in calibration and in
    the descriptive features without mutating `clean_set` (which is append-only).
    """
    stored = pd.to_numeric(frame.get("stored_velocity"), errors="coerce")
    override = pd.to_numeric(frame.get("override_velocity"), errors="coerce")
    rep_mean = pd.to_numeric(frame.get("rep_velocity"), errors="coerce")
    stored = stored.where(stored > 0)
    velocity = override.where(override.notna(), stored)
    source = pd.Series(
        ["override" if pd.notna(value) else None for value in override], index=frame.index
    )
    source = source.where(source.notna(),
                          pd.Series(["stored" if pd.notna(v) else None for v in stored],
                                    index=frame.index))
    derived = velocity.isna() & rep_mean.notna()
    velocity = velocity.where(velocity.notna(), rep_mean)
    source = source.where(~derived, "rep_mean")
    frame["velocity_mps"] = velocity
    frame["velocity_source"] = source
    frame["velocity_present"] = velocity.notna() & (velocity > 0)
    return frame


def e1rm_override(conn, exercise_id: str, on_date: str) -> dict | None:
    """The override in force for this lift on this date, if any.

    The latest row wins; an expired or future-dated row never applies. A NULL `expires_on`
    means "until replaced". A withdrawal effective on or before the date removes the
    override from that date; a later override (or an override created after a same-day
    withdrawal) wins again. The comparison is (effective_from, created_at), with a withdrawal
    winning an exact tie because it is the explicit "no override" record.
    """
    row = conn.execute(
        """
        SELECT * FROM e1rm_override
         WHERE exercise_id = ?
           AND effective_from <= ?
           AND (expires_on IS NULL OR expires_on >= ?)
         ORDER BY effective_from DESC, override_id DESC
         LIMIT 1
        """,
        (str(exercise_id), str(on_date), str(on_date)),
    ).fetchone()
    if row is None:
        return None
    withdrawal = conn.execute(
        """
        SELECT * FROM e1rm_override_withdrawal
         WHERE exercise_id = ?
           AND effective_from <= ?
         ORDER BY effective_from DESC, withdrawal_id DESC
         LIMIT 1
        """,
        (str(exercise_id), str(on_date)),
    ).fetchone()
    if withdrawal is not None and (
        str(withdrawal["effective_from"]), str(withdrawal["created_at"])
    ) >= (str(row["effective_from"]), str(row["created_at"])):
        return None
    return dict(row)


def last_measured_override(conn, exercise_id: str) -> dict | None:
    """The most recent *test-derived* override, regardless of its effective window.

    Used to enforce the testing interval: an expired override still proves the test happened.
    """
    row = conn.execute(
        """
        SELECT * FROM e1rm_override
         WHERE exercise_id = ? AND source = 'measured'
         ORDER BY effective_from DESC, override_id DESC
         LIMIT 1
        """,
        (str(exercise_id),),
    ).fetchone()
    return dict(row) if row is not None else None


def e1rm_overrides(conn) -> list[dict]:
    return [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM e1rm_override ORDER BY exercise_id, effective_from DESC, override_id DESC"
        )
    ]


def e1rm_override_withdrawals(conn) -> list[dict]:
    """Every withdrawal row, newest first within each lift (append-only audit history)."""
    return [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM e1rm_override_withdrawal"
            " ORDER BY exercise_id, effective_from DESC, withdrawal_id DESC"
        )
    ]


def e1rm_override_by_id(conn, override_id: int) -> dict | None:
    row = conn.execute(
        "SELECT * FROM e1rm_override WHERE override_id = ?", (int(override_id),)
    ).fetchone()
    return dict(row) if row is not None else None


def volume_exemptions(conn, *, start: str, end: str) -> list[dict]:
    """Volume sets removed by safety/recovery rules in [start, end] (DEC-VOLUME-06)."""
    rows = conn.execute(
        """
        SELECT * FROM volume_exemption
         WHERE effective_on >= ? AND effective_on <= ?
         ORDER BY effective_on, exemption_id
        """,
        (str(start), str(end)),
    ).fetchall()
    return [dict(row) for row in rows]


def athlete_profile(conn, *, as_of: str | None = None) -> dict | None:
    """The current profile, or the version in force on `as_of`.

    A profile version is append-only and dated by `effective_from` (DEC-STATE-03), so a
    retrospective read must take the latest version at or before its date. Reading the current
    version for a historical date would let a later edit change an earlier evaluation.
    """
    if as_of is None:
        row = conn.execute(
            "SELECT * FROM athlete_profile "
            "ORDER BY effective_from DESC, profile_id DESC LIMIT 1"
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM athlete_profile WHERE effective_from <= ? "
            "ORDER BY effective_from DESC, profile_id DESC LIMIT 1",
            (str(as_of),),
        ).fetchone()
    return dict(row) if row is not None else None


# A row with no declared onset is read as having always applied ("missing is not pass").
# A supersession chain compares these day strings, so the sentinel must sort before any real
# date: a successor without a `since` therefore ends its predecessor everywhere.
_ALWAYS_IN_FORCE = "0000-01-01"


def _constraint_start(row: Mapping[str, Any]) -> str:
    """The day a row's rule takes effect.

    A retirement is an act, not a condition: its tombstone copies the parent's declared
    dates, so the only record of *when* the athlete ended the rule is the day the tombstone
    was appended. Every other row uses its own declared `since`.
    """
    if row.get("retired"):
        created = row.get("created_at")
        return str(created)[:10] if created else _ALWAYS_IN_FORCE
    since = row.get("since")
    return _ALWAYS_IN_FORCE if since is None else str(since)


def athlete_constraints(conn, *, as_of: str | None = None) -> list[dict]:
    """The constraints in force on `as_of`, one per supersession chain.

    `as_of` is the day being judged, and a row applies when the athlete's own dates say so:
    `since` is not later than that day, and `settled_on` is not earlier. Those are declared
    dates, not write timestamps, for the same reason a suitability rating is bounded by
    `rated_on`: the date the athlete means is the one that governs the answer. A constraint
    that states it began after the day in question therefore cannot veto or permit it.

    So `since: 2026-11-28` recorded today leaves 2026-06-01 alone; a row with no `since` is
    in force wherever it is read, which is the conservative reading of an unstated onset
    (missing is not pass).

    Supersession is resolved as of the same day. A replacement ends its predecessor from the
    replacement's own `since`; with no declared onset it is read as always in force, which
    ends the predecessor everywhere, exactly as an original row with no onset applies
    everywhere. A tombstone contributes no rule and has no onset of its own, so it ends its
    predecessor from the day the retirement was recorded. A historical evaluation therefore
    sees the rule that actually governed that day: a hard exclusion replaced in June still
    vetoes a May prescription, and a retirement today leaves every earlier day alone.

    Without `as_of` the answer is "in force today".
    """
    day = str(as_of or dt.date.today().isoformat())
    rows = [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM athlete_constraint ORDER BY constraint_id"
        )
    ]
    # The chain is linear (migration 0088's unique index), so each parent has at most one
    # successor. Map parent -> the row that ends it.
    successor = {
        int(row["supersedes_constraint_id"]): row
        for row in rows
        if row.get("supersedes_constraint_id") is not None
    }

    def end_of(row: Mapping[str, Any]) -> str | None:
        """The first day the row no longer applies; None when nothing ends it."""
        ends: list[str] = []
        settled = row.get("settled_on")
        if settled is not None:
            ends.append(str(settled))
        child = successor.get(int(row["constraint_id"]))
        if child is not None:
            ends.append(_constraint_start(child))
        return min(ends) if ends else None

    current: list[dict] = []
    for row in rows:
        if row.get("retired"):
            continue
        start = _constraint_start(row)
        end = end_of(row)
        if start > day:
            continue
        if end is not None and day >= end:
            continue
        current.append(row)
    return current


def athlete_constraint_history(conn) -> list[dict]:
    """Every constraint row, newest first, with the chain each tombstone or replacement ends."""
    return [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM athlete_constraint ORDER BY constraint_id DESC"
        )
    ]


def exercise_suitability(
    conn, *, as_of: str | None = None
) -> dict[str, dict]:
    """The latest rating per exercise; earlier ratings stay in the table as history.

    `as_of` selects the latest rating dated on or before that day. A rating recorded later
    must not reach a retrospective evaluation: it would change a selection already made.
    """
    if as_of is None:
        rows = conn.execute(
            """
            SELECT s.* FROM exercise_suitability s
              JOIN (SELECT exercise_id, MAX(rated_on) AS latest
                      FROM exercise_suitability GROUP BY exercise_id) l
                ON l.exercise_id = s.exercise_id AND l.latest = s.rated_on
            """
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT s.* FROM exercise_suitability s
              JOIN (SELECT exercise_id, MAX(rated_on) AS latest
                      FROM exercise_suitability
                     WHERE rated_on <= ?
                     GROUP BY exercise_id) l
                ON l.exercise_id = s.exercise_id AND l.latest = s.rated_on
            """,
            (str(as_of),),
        ).fetchall()
    return {str(row["exercise_id"]): dict(row) for row in rows}


def suitability_on(conn, exercise_id: str, rated_on: str) -> dict | None:
    """The rating recorded for exactly this exercise and day, if any.

    The table is append-only with one row per `(exercise_id, rated_on)`. The web write path
    reads this first so an accidental repeat of the same rating is a no-op instead of a
    SQLite UNIQUE error, and a different rating for the same day can be refused with a
    message that names the rule.
    """
    row = conn.execute(
        "SELECT * FROM exercise_suitability WHERE exercise_id = ? AND rated_on = ?",
        (exercise_id, rated_on),
    ).fetchone()
    return dict(row) if row is not None else None


def symptom_for_date(conn, on_date: str, *, timing: str = "pre_session",
                     region: str = "low_back") -> dict | None:
    """The latest pre-session entry for a date, or None when none was logged.

    `region` defaults to `low_back` so the back rules keep reading the back: a knee entry must
    never trigger MOD-BACK-001 (DEC-SYMPTOM-03).
    """
    row = conn.execute(
        """
        SELECT * FROM symptom_log
         WHERE logged_on = ? AND timing = ? AND region = ?
         ORDER BY log_id DESC LIMIT 1
        """,
        (str(on_date), timing, region),
    ).fetchone()
    return dict(row) if row is not None else None


def latest_symptom(conn, on_or_before: str, *, timing: str = "pre_session",
                   region: str = "low_back") -> dict | None:
    """The most recent entry for a region at or before a date.

    Defaults to `low_back`: the back rules must not be driven by another region's symptom.
    """
    row = conn.execute(
        """
        SELECT * FROM symptom_log
         WHERE logged_on <= ? AND timing = ? AND region = ?
         ORDER BY logged_on DESC, log_id DESC LIMIT 1
        """,
        (str(on_or_before), timing, region),
    ).fetchone()
    return dict(row) if row is not None else None


def declared_breaks(conn) -> list[dict]:
    """Every break row, including cancellation records, oldest first."""
    return [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM declared_break ORDER BY starts_on, break_id"
        )
    ]


def latest_scheduled_deload_postponement(
    conn, *, as_of: str | None = None,
) -> dict | None:
    if as_of is None:
        row = conn.execute(
            "SELECT * FROM scheduled_deload_postponement "
            "ORDER BY postponement_id DESC LIMIT 1"
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM scheduled_deload_postponement WHERE recorded_on <= ? "
            "ORDER BY postponement_id DESC LIMIT 1",
            (str(as_of),),
        ).fetchone()
    return dict(row) if row is not None else None


def scheduled_deload_postponement_by_operation(conn, operation_id: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM scheduled_deload_postponement WHERE operation_id = ?",
        (operation_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def latest_region_symptom(conn, on_or_before: str, *, region: str) -> dict | None:
    """The most recent entry for a region at or before a date, at **any** timing.

    The regional deload policy reads this: a flare logged after a session is still an active
    flare, so looking only at pre-session rows would let a post-session or next-morning
    reading go unseen. The back rules keep their stricter pre-session reading
    (``latest_symptom``); this is deliberately a second, wider question, not a replacement.
    """
    row = conn.execute(
        """
        SELECT * FROM symptom_log
         WHERE logged_on <= ? AND region = ?
         ORDER BY logged_on DESC, log_id DESC LIMIT 1
        """,
        (str(on_or_before), region),
    ).fetchone()
    return dict(row) if row is not None else None


def latest_scheduled_deload_decision(conn, event_id: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM scheduled_deload_decision WHERE event_id = ? "
        "ORDER BY decision_id DESC LIMIT 1",
        (str(event_id),),
    ).fetchone()
    return dict(row) if row is not None else None


def latest_pending_scheduled_deload_deferral(
    conn, *, not_before_window: str | None = None,
) -> dict | None:
    """The newest deferred event with no later decision for that event.

    `not_before_window` retires an older block: once the schedule has produced a newer
    occurrence, its window start is later than the deferred event's, so that deferral is no
    longer pending. The historical row is kept and stays readable; only its eligibility ends.
    """
    sql = (
        "SELECT decision.* FROM scheduled_deload_decision AS decision "
        "WHERE decision.decision = 'deferred' AND NOT EXISTS ("
        "SELECT 1 FROM scheduled_deload_decision AS later "
        "WHERE later.event_id = decision.event_id "
        "AND later.decision_id > decision.decision_id"
        ")"
    )
    params: list[object] = []
    if not_before_window is not None:
        sql += " AND decision.window_starts_on >= ?"
        params.append(str(not_before_window))
    sql += " ORDER BY decision.decision_id DESC LIMIT 1"
    row = conn.execute(sql, params).fetchone()
    return dict(row) if row is not None else None


def scheduled_deload_decision_by_operation(conn, operation_id: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM scheduled_deload_decision WHERE operation_id = ?",
        (str(operation_id),),
    ).fetchone()
    return dict(row) if row is not None else None


def symptom_entries(conn, *, since: str | None = None,
                    region: str | None = None) -> list[dict]:
    clauses: list[str] = []
    params: list[object] = []
    if since is not None:
        clauses.append("l.logged_on >= ?")
        params.append(since)
    if region is not None:
        clauses.append("l.region = ?")
        params.append(region)
    sql = (
        "SELECT l.*, s.occurred_on AS attributed_session_on "
        "FROM symptom_log l LEFT JOIN session s "
        "ON s.session_id = l.attributed_session_id"
    )
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY l.logged_on, l.log_id"
    rows = [dict(row) for row in conn.execute(sql, params)]
    # Characters are a child table, so one extra query serves every row. The list keeps the
    # order the athlete chose; a reading with none gets an empty list, never a null.
    characters = _symptom_characters(conn, [int(row["log_id"]) for row in rows])
    for row in rows:
        row["characters"] = characters.get(int(row["log_id"]), [])
    return rows


def _symptom_characters(conn, log_ids: list[int]) -> dict[int, list[str]]:
    found: dict[int, list[str]] = {}
    # Chunked because SQLite caps bound parameters; the history view can ask for everything.
    for start in range(0, len(log_ids), 900):
        chunk = log_ids[start:start + 900]
        placeholders = ",".join("?" for _ in chunk)
        for row in conn.execute(
            "SELECT log_id, character_id FROM symptom_character "
            f"WHERE log_id IN ({placeholders}) ORDER BY log_id, rowid",
            chunk,
        ):
            found.setdefault(int(row["log_id"]), []).append(str(row["character_id"]))
    return found


def latest_rubric_marks(conn) -> list[dict]:
    """The most recent mark per (session, item), newest session first.

    `rubric_mark` is append-only, so the latest row wins; an earlier mark stays in the table
    as history but no longer participates in calibration.
    """
    rows = conn.execute(
        """
        SELECT m.session_id, m.item, m.score, m.confidence, m.rubric_version, m.marked_at
          FROM rubric_mark m
          JOIN session s ON s.session_id = m.session_id
          JOIN (
                SELECT session_id, item, MAX(mark_id) AS keep_id
                  FROM rubric_mark
              GROUP BY session_id, item
               ) latest
            ON latest.keep_id = m.mark_id
         WHERE s.needs_review = 0 AND s.voided = 0
      ORDER BY m.session_id DESC, m.item
        """
    ).fetchall()
    return [dict(row) for row in rows]


# Manual HRV entered before this instant measured the old definition ("newest SDNN sample"),
# not a recovery night. It must not override the recovery series; a manual HRV recorded from
# here on is a recovery value and keeps its usual precedence over HealthKit.
RECOVERY_HRV_CUTOVER = "2026-11-18T00:00:00+00:00"


def _after_recovery_cutover(recorded_at: object) -> bool:
    try:
        stamp = dt.datetime.fromisoformat(str(recorded_at).replace("Z", "+00:00"))
    except ValueError:
        return False
    return stamp >= dt.datetime.fromisoformat(RECOVERY_HRV_CUTOVER)


def _effective_readiness_rows(conn, start: str, end: str) -> dict[str, dict]:
    """Merge imported readiness, HealthKit observations and manual/preset entries.

    Precedence is manual/preset > HealthKit > imported. Every readiness consumer must use this
    helper (directly or through readiness_day/readiness_series/readiness_history) so a HealthKit
    value cannot be interpreted differently in Today, history, scoring or baseline eligibility.

    HRV is the exception: it comes only from the hrv_recovery series (a night's median), or from a
    manual entry recorded after RECOVERY_HRV_CUTOVER. The raw newest-sample HRV and imported HRV
    never reach readiness, because they measured a different quantity.
    """
    base_rows = {
        str(row["on_date"]): dict(row)
        for row in conn.execute(
            """
            SELECT * FROM readiness_day
             WHERE on_date BETWEEN ? AND ?
             ORDER BY on_date
            """,
            (str(start), str(end)),
        )
    }
    entries = conn.execute(
        """
        SELECT on_date, field, value, source, recorded_at, entry_id
          FROM readiness_entry
         WHERE on_date BETWEEN ? AND ?
         ORDER BY on_date, recorded_at, rowid
        """,
        (str(start), str(end)),
    ).fetchall()
    healthkit = healthkit_readiness.latest_observations(conn, str(start), str(end))
    recovery = hrv_recovery.latest_by_date(conn, str(start), str(end))

    days = set(base_rows) | set(healthkit) | {str(entry["on_date"]) for entry in entries}
    merged_by_day: dict[str, dict] = {}
    for day in sorted(days):
        base = base_rows.get(day)
        merged: dict = dict(base) if base is not None else {"on_date": day}
        sources: dict[str, str] = {}
        if base is not None:
            for field in readiness_utils.READINESS_FIELDS:
                if base.get(field) is not None:
                    sources[field] = "import"

        healthkit_provenance: dict[str, dict] = {}
        for field in healthkit_readiness.FIELDS:
            # Readiness reads the recovery series for HRV, never the newest raw sample. The raw
            # series stays in healthkit_readiness for audit; an imported or manually entered
            # HRV is explicit user data and keeps its existing precedence.
            if field == "hrv_ms":
                continue
            observation = healthkit.get(day, {}).get(field)
            if observation is None:
                continue
            merged[field] = observation["value"]
            sources[field] = "healthkit"
            healthkit_provenance[field] = healthkit_readiness.provenance(observation)

        # A recovery night replaces whatever imported value the day carried, so one definition
        # drives the baseline. The manual loop below may still override it, but only with a
        # recovery-era entry; old manual and imported values are removed here and cannot return.
        recovered = recovery.get(day)
        if recovered is not None:
            merged["hrv_ms"] = recovered["value"]
            sources["hrv_ms"] = "hrv_recovery"
            healthkit_provenance["hrv_ms"] = hrv_recovery.provenance(recovered)
        else:
            merged["hrv_ms"] = None
            sources.pop("hrv_ms", None)
            healthkit_provenance.pop("hrv_ms", None)

        manual_note: dict[str, dict] = {}
        manual_fields: list[str] = []
        for entry in entries:
            if str(entry["on_date"]) != day:
                continue
            field = str(entry["field"])
            if (field == "hrv_ms" and str(entry["source"]) == "manual"
                    and not _after_recovery_cutover(entry["recorded_at"])):
                continue
            if str(entry["source"]) == "manual" and base is not None:
                manual_note[field] = {
                    "imported": base.get(field),
                    "manual": entry["value"],
                    "winner": "manual",
                }
            merged[field] = entry["value"]
            sources[field] = str(entry["source"])
            if str(entry["source"]) == "manual":
                manual_fields.append(field)

        merged["sources"] = sources
        merged["healthkit"] = healthkit_provenance
        merged["manual_merge_note"] = json.dumps(manual_note, sort_keys=True)
        merged["manual_fields"] = sorted(set(manual_fields))
        merged_by_day[day] = merged
    return merged_by_day


def readiness_metric_keys(conn, before: str) -> set[str]:
    """Registry metric keys declared by any version effective on or before `before`.

    The union is deliberate: a date may predate a metric being disabled, and a historical row
    is still readiness data even when the current version no longer scores it.
    """
    keys: set[str] = set()
    rows = conn.execute(
        "SELECT payload_json FROM readiness_registry WHERE effective_from <= ?",
        (str(before),),
    )
    for row in rows:
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            continue
        for metric in payload.get("metrics") or []:
            key = metric.get("key")
            if isinstance(key, str) and key:
                keys.add(key)
    return keys


def readiness_field_names(conn, before: str) -> set[str]:
    """Every field that can make a date readiness data: legacy fields plus registry metrics."""
    return set(readiness_utils.READINESS_FIELDS) | readiness_metric_keys(conn, before)


def readiness_day(conn, on_date: str) -> dict | None:
    """One canonical effective readiness row, or None when the date has no usable data.

    Imported values come from readiness_day, HealthKit observations are the middle layer, and
    manual/preset entries win **per field** (DEC-READINESS-03). This is why a partial manual
    reading does not erase the imported fields around it.
    """
    day = str(on_date)
    merged = _effective_readiness_rows(conn, day, day).get(day)
    fields = readiness_field_names(conn, day)
    if merged is None or not any(merged.get(field) is not None for field in fields):
        return None
    return merged


def readiness_series(conn, start: str, end: str, fields: tuple[str, ...]) -> list[dict]:
    """Effective readiness values for an inclusive date window, observed dates only.

    Uses the same canonical merge as readiness_day and readiness_history. Dates with no requested
    value are omitted rather than filled.
    """
    wanted = tuple(str(field) for field in fields)
    rows = _effective_readiness_rows(conn, str(start), str(end))
    points = []
    for day in sorted(rows):
        row = rows[day]
        values = {
            field: row.get(field) for field in wanted
            if row.get(field) is not None
        }
        if not values:
            continue
        points.append({
            "date": day,
            **values,
            "sources": {field: row["sources"][field] for field in values},
            "healthkit": {
                field: row["healthkit"][field]
                for field in values if field in row.get("healthkit", {})
            },
        })
    return points


def readiness_history(conn, before: str, days: int = 28) -> list[dict]:
    """Effective readiness rows in the window [before-days, before), newest last.

    The baseline for HRV/RHR must include manual and HealthKit values, not just the imported
    row, or an entered/imported morning reading would silently not count.
    """
    boundary = dt.date.fromisoformat(str(before))
    start = (boundary - dt.timedelta(days=int(days))).isoformat()
    end = (boundary - dt.timedelta(days=1)).isoformat()
    rows = _effective_readiness_rows(conn, start, end)
    return [rows[day] for day in sorted(rows)]


def readiness_rows(conn, start: str, end: str) -> dict[str, dict]:
    """Effective merged readiness rows for an inclusive window.

    A thin public wrapper over the canonical merge, used when a caller needs the whole row for
    several dates and must not re-read the window once per date.
    """
    return _effective_readiness_rows(conn, str(start), str(end))


def readiness_contexts(conn, start: str, end: str) -> dict[str, list[str]]:
    """Current context flags per date in one read, latest occurrence first."""
    rows = conn.execute(
        "SELECT on_date, flag FROM readiness_context "
        "WHERE on_date BETWEEN ? AND ? "
        "ORDER BY on_date, created_at DESC, context_id DESC",
        (str(start), str(end)),
    ).fetchall()
    out: dict[str, list[str]] = {}
    for row in rows:
        day = str(row["on_date"])
        flags = out.setdefault(day, [])
        flag = str(row["flag"])
        if flag not in flags:
            flags.append(flag)
    return out


def readiness_overrides(conn, start: str, end: str) -> dict[str, dict]:
    """The latest readiness override per date in one read."""
    rows = conn.execute(
        "SELECT * FROM readiness_override WHERE effective_on BETWEEN ? AND ? "
        "ORDER BY effective_on, created_at DESC, rowid DESC",
        (str(start), str(end)),
    ).fetchall()
    out: dict[str, dict] = {}
    for row in rows:
        out.setdefault(str(row["effective_on"]), dict(row))
    return out


def readiness_registry_rows(conn, before: str) -> list[dict]:
    """Registry rows effective on or before a date, oldest first."""
    rows = conn.execute(
        "SELECT * FROM readiness_registry WHERE effective_from <= ? "
        "ORDER BY effective_from, registry_id",
        (str(before),),
    ).fetchall()
    return [dict(row) for row in rows]


def readiness_dates(conn, start: str, end: str) -> list[str]:
    """Dates with at least one effective readiness value in the inclusive window."""
    rows = _effective_readiness_rows(conn, str(start), str(end))
    fields = readiness_field_names(conn, str(end))
    return [
        day for day in sorted(rows)
        if any(rows[day].get(field) is not None for field in fields)
    ]


def readiness_override(conn, on_date: str) -> dict | None:
    """The readiness override in force for a date (the latest row), or None."""
    row = conn.execute(
        """
        SELECT * FROM readiness_override
         WHERE effective_on = ?
         ORDER BY created_at DESC, rowid DESC
         LIMIT 1
        """,
        (str(on_date),),
    ).fetchone()
    return dict(row) if row is not None else None


def sessions(conn, *, start: str | None = None, end: str | None = None,
             include_voided: bool = False) -> pd.DataFrame:
    """Reconstructed session fragments, ordered by date and creation.

    A training day may hold more than one fragment. Use the training-day helper when a
    report needs day-level counts. History passes ``include_voided`` so a voided fragment
    remains visible and can be unvoided.
    """
    clauses: list[str] = []
    if not include_voided:
        clauses.append("voided = 0")
    params: list[object] = []
    if start is not None:
        clauses.append("occurred_on >= ?")
        params.append(start)
    if end is not None:
        clauses.append("occurred_on <= ?")
        params.append(end)
    sql = "SELECT * FROM session"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY occurred_on, created_at, session_id"
    rows = [dict(row) for row in conn.execute(sql, params)]
    frame = pd.DataFrame(rows)
    if not frame.empty:
        frame["occurred_on"] = pd.to_datetime(frame["occurred_on"])
    return frame


def _flags_to_ingest_form(raw: str) -> str:
    """JSON list in the column -> the ";"-joined form the ingest layer emits."""
    try:
        values = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        return str(raw or "")
    return ";".join(str(v) for v in values)


def metric_definitions(conn) -> dict[str, dict]:
    rows = conn.execute("SELECT * FROM metric_definition ORDER BY metric_key")
    return {str(row["metric_key"]): dict(row) for row in rows}


def readiness_registry_row(conn, on_date: str) -> dict | None:
    """Effective readiness registry for a date: latest effective_from <= date.

    The payload is validated by the readiness registry model, not here; this is the read path
    and mirrors the settings_profile semantic so a dated prescription sees the version that
    was effective for it.
    """
    row = conn.execute(
        "SELECT * FROM readiness_registry WHERE effective_from <= ? "
        "ORDER BY effective_from DESC, registry_id DESC LIMIT 1",
        (on_date,),
    ).fetchone()
    return dict(row) if row else None


def readiness_input_specs(conn, on_date: str) -> dict[str, dict]:
    """Accepted readiness inputs for a date.

    Enabled registry metrics plus the two non-score inputs that are still stored here:
    bodyweight (a measurement) and the wearable score (a blend input). A disabled or unknown
    metric is absent, so callers reject it rather than storing a value nothing reads.
    """
    specs: dict[str, dict] = {
        "bodyweight_kg": {"role": "measure"},
        "wearable_score": {"role": "wearable"},
    }
    row = readiness_registry_row(conn, on_date)
    if row is None:
        return specs
    payload = json.loads(row["payload_json"])
    definitions = metric_definitions(conn)
    for metric in payload.get("metrics") or []:
        if not metric.get("enabled"):
            continue
        definition = definitions.get(metric["key"]) or {}
        specs[str(metric["key"])] = {
            "role": metric.get("role"),
            "scale_min": definition.get("scale_min"),
            "scale_max": definition.get("scale_max"),
            "label": definition.get("label"),
        }
    return specs


def readiness_registry_history(conn, limit: int = 50) -> list[dict]:
    """Registry versions, newest first; history is read-only and append-only."""
    rows = conn.execute(
        "SELECT * FROM readiness_registry "
        "ORDER BY effective_from DESC, registry_id DESC LIMIT ?",
        (int(limit),),
    )
    return [dict(row) for row in rows]


def measurements(
    conn,
    *,
    metric_key: str | None = None,
    since: str | None = None,
    until: str | None = None,
) -> list[dict]:
    """Periodic measurements in date order; append-only, so a correction is a later row."""
    clauses: list[str] = []
    params: list[object] = []
    if metric_key is not None:
        clauses.append("metric_key = ?")
        params.append(metric_key)
    if since is not None:
        clauses.append("measured_on >= ?")
        params.append(since)
    if until is not None:
        clauses.append("measured_on <= ?")
        params.append(until)
    sql = "SELECT * FROM measurement"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY measured_on, created_at, measurement_id"
    return [dict(row) for row in conn.execute(sql, params)]


def session_feedback(conn, session_id: str) -> dict | None:
    row = conn.execute(
        """
        SELECT * FROM session_feedback
        WHERE session_id = ?
        -- recorded_at has millisecond resolution; rowid breaks ties in insertion order.
        ORDER BY recorded_at DESC, rowid DESC
        LIMIT 1
        """,
        (str(session_id),),
    ).fetchone()
    return dict(row) if row is not None else None


def session_feedback_all(conn) -> list[dict]:
    return [
        dict(row) for row in conn.execute(
            "SELECT * FROM session_feedback ORDER BY recorded_at, feedback_id"
        )
    ]


def latest_maintenance_review(conn, task_key: str) -> dict | None:
    row = conn.execute(
        """
        SELECT * FROM maintenance_review
         WHERE task_key = ?
         ORDER BY reviewed_on DESC, rowid DESC LIMIT 1
        """,
        (str(task_key),),
    ).fetchone()
    return dict(row) if row is not None else None


def high_intensity_exposures(conn, end: str | None = None,
                            days: int = 7) -> list[dict]:
    """Recent exposures, newest first, within a calendar-day lookback."""
    params: list[object] = []
    where = ""
    if end is not None:
        where = "WHERE performed_on <= ? AND performed_on >= date(?, ?)"
        params.extend((str(end), str(end), f"-{int(days)} day"))
    rows = conn.execute(
        f"SELECT * FROM high_intensity_exposure {where} "
        "ORDER BY performed_on DESC, created_at DESC",
        params,
    ).fetchall()
    return [dict(row) for row in rows]


def readiness_context(conn, on_date: str) -> list[str]:
    """Current context flags for a date, latest occurrence first."""
    rows = conn.execute(
        "SELECT flag FROM readiness_context WHERE on_date = ? "
        "ORDER BY created_at DESC, context_id DESC",
        (str(on_date),),
    ).fetchall()
    seen = []
    for row in rows:
        flag = str(row["flag"])
        if flag not in seen:
            seen.append(flag)
    return seen

def shadow_decisions(conn, *, since: str | None = None,
                     component: str | None = None, limit: int = 200) -> list[dict]:
    """Append-only shadow decisions, newest first (DEC-SHADOW-01)."""
    clauses: list[str] = []
    params: list[object] = []
    if since is not None:
        clauses.append("evaluated_on >= ?")
        params.append(str(since))
    if component is not None:
        clauses.append("component = ?")
        params.append(str(component))
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = conn.execute(
        f"SELECT * FROM shadow_decision{where} ORDER BY evaluated_on DESC, created_at DESC LIMIT ?",
        (*params, int(limit)),
    ).fetchall()
    return [dict(row) for row in rows]


def prescription_detail(
    conn, *, prescription_id: str | None = None, on_date: str | None = None
) -> dict | None:
    """Read one persisted prescription with its items and recorded modifiers.

    This is a fetch, not a calculation: the rows are the append-only artifact the prescription
    engine wrote. With neither identifier it returns the newest prescription, which is what an
    "explain the latest plan" caller means. An issued plan that was never started has no row here,
    so it cannot be returned as a persisted prescription.
    """
    if prescription_id is not None:
        row = conn.execute(
            "SELECT * FROM prescription WHERE prescription_id = ?", (str(prescription_id),)
        ).fetchone()
    elif on_date is not None:
        row = conn.execute(
            "SELECT * FROM prescription WHERE for_date = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (str(on_date),),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM prescription ORDER BY created_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
    if row is None:
        return None
    data = dict(row)
    items = conn.execute(
        "SELECT * FROM prescription_item WHERE prescription_id = ? ORDER BY order_index",
        (data["prescription_id"],),
    ).fetchall()
    modifiers = conn.execute(
        "SELECT modifier_key, applied_on, detail_json FROM prescription_modifier "
        "WHERE prescription_id = ? ORDER BY applied_on, modifier_key",
        (data["prescription_id"],),
    ).fetchall()
    parsed_items = []
    for item in items:
        entry = dict(item)
        entry["rationale_refs"] = _json_list(entry.get("rationale_refs"))
        parsed_items.append(entry)
    data["items"] = parsed_items
    data["calibration_ids"] = _json_list(data.get("calibration_ids"))
    data["modifiers"] = [
        {
            "modifier_key": str(modifier["modifier_key"]),
            "applied_on": str(modifier["applied_on"]),
            "detail": _json_object(modifier["detail_json"]),
        }
        for modifier in modifiers
    ]
    return data


def _json_list(value: object) -> list:
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return []
        return parsed if isinstance(parsed, list) else []
    return list(value) if isinstance(value, (list, tuple)) else []


def _json_object(value: object) -> dict:
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return dict(value) if isinstance(value, dict) else {}

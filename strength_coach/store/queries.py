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
from functools import lru_cache
from typing import Any, cast

import pandas as pd

from strength_coach.domain import rir as rir_mod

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

#: The clean-set joins and leaf/void filters both `_clean_sets_query` and
#: `clean_set_counts` use. Keep the two counting paths on one definition.
_CLEAN_SET_BASE_SQL = (
    " FROM clean_set s JOIN raw_row r ON r.raw_id = s.raw_id"
    " JOIN session sess ON sess.session_id = s.session_id"
    " WHERE s.voided = 0 AND sess.voided = 0 AND NOT EXISTS ("
    "SELECT 1 FROM clean_set child WHERE child.supersedes_id = s.set_id)"
)


def _clean_set_key_covers(cached: tuple, wanted: tuple) -> bool:
    """Whether a cached filters tuple can answer another filters tuple by slicing."""
    cached_start, cached_end, cached_ids = cached
    wanted_start, wanted_end, wanted_ids = wanted
    if cached_start is not None and (
        wanted_start is None or pd.Timestamp(cached_start) > pd.Timestamp(wanted_start)
    ):
        return False
    if cached_end is not None and (
        wanted_end is None or pd.Timestamp(cached_end) < pd.Timestamp(wanted_end)
    ):
        return False
    if cached_ids is None:
        return True
    return wanted_ids is not None and set(wanted_ids) <= set(cached_ids)


def _clean_set_slice(frame: pd.DataFrame, key: tuple) -> pd.DataFrame:
    """Narrow a cached clean-set frame to one `(start, end, exercise_ids)` filter."""
    start, end, ids = key
    out = frame
    if start is not None:
        out = out[out["date"] >= pd.Timestamp(start)]
    if end is not None:
        out = out[out["date"] <= pd.Timestamp(end)]
    if ids is not None:
        out = out[out["exercise_id"].isin(ids)]
    return out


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

    def subset(self, key: tuple) -> pd.DataFrame | None:
        """Return a sliced copy from any cached superset of `key`, if one exists."""
        self._refresh()
        for cached_key, frame in self._frames.items():
            if _clean_set_key_covers(cached_key, key):
                return _clean_set_slice(frame, key)
        return None

    def put(self, key: tuple, frame: pd.DataFrame) -> None:
        self._refresh()
        self._frames[key] = frame


_CLEAN_SETS_SNAPSHOT: ContextVar[_CleanSetsSnapshot | None] = ContextVar(
    "clean_sets_snapshot", default=None
)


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
    copies. A cached superset (an unbounded or wider frame) answers narrower date/exercise
    filters by slicing instead of re-querying. Outside it, behaviour is unchanged.
    """
    ids = None if exercise_ids is None else tuple(str(item) for item in exercise_ids)
    snapshot = _CLEAN_SETS_SNAPSHOT.get()
    if snapshot is None or snapshot.conn is not conn:
        return _clean_sets_query(conn, start=start, end=end, exercise_ids=ids)
    key = (start, end, ids)
    frame = snapshot.get(key)
    if frame is None:
        frame = snapshot.subset(key)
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
    ) + _CLEAN_SET_BASE_SQL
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

    cursor = conn.execute(sql, params)
    names = [column[0] for column in cursor.description]
    rows = [tuple(row) for row in cursor]
    if not rows:
        return pd.DataFrame(columns=list(_SET_COLUMNS.values()) + ["rir_class", "total_load_kg"])

    frame = pd.DataFrame(rows, columns=names).rename(columns=_SET_COLUMNS)
    frame["date"] = pd.to_datetime(frame["date"])
    frame["set_id"] = frame["set_id"].astype(int)
    frame["is_working_set"] = frame["is_working_set"].astype(bool)
    frame = _effective_velocity(frame)
    frame["rir_class"] = frame["rir"].map(
        lambda value: rir_mod.classify(cast(Any, value)).klass
    )
    frame["total_load_kg"] = frame["load_kg"]
    frame["flags"] = frame["flags"].map(_flags_to_ingest_form)
    frame["source_row"] = frame["source_row"].astype(int)
    return frame


def clean_set_counts(conn, *, end: str, since: str) -> tuple[int, int]:
    """Count clean sets through `end`, and those on/after `since`, without materializing them.

    The same leaf/void filters as `clean_sets`; the two return values are
    `(total_through_end, at_or_after_since)`. Status surfaces use this instead
    of loading and enriching the whole history just to display two counts.
    """
    row = conn.execute(
        "SELECT COUNT(*) AS total,"
        " COALESCE(SUM(CASE WHEN s.occurred_on >= ? THEN 1 ELSE 0 END), 0) AS recent"
        + _CLEAN_SET_BASE_SQL
        + " AND s.occurred_on <= ?",
        (since, end),
    ).fetchone()
    return int(row[0]), int(row[1])


def _effective_velocity(frame: pd.DataFrame) -> pd.DataFrame:
    """One velocity truth per set: override > stored mean > mean of the per-rep rows.

    A set whose only velocity is a per-rep series used to read as "no velocity" because
    `velocity_present` was derived from the set mean alone. The per-rep mean is the same
    quantity the device exports, so deriving it here keeps those sets in calibration and in
    the descriptive features without mutating `clean_set` (which is append-only).
    """
    stored = pd.to_numeric(frame["stored_velocity"], errors="coerce")
    override = pd.to_numeric(frame["override_velocity"], errors="coerce")
    rep_mean = pd.to_numeric(frame["rep_velocity"], errors="coerce")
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


def recorded_day(created_at: Any) -> str:
    """The local calendar day of a stored UTC ``created_at`` stamp.

    Session dates are local. Cutting the stamp at ten characters gives the UTC day, which
    west of UTC is already tomorrow in the evening, so a reading just logged would be
    ignored by that evening's session.
    """
    text = str(created_at or "")
    try:
        stamp = dt.datetime.fromisoformat(text)
    except ValueError:
        return text[:10]
    return (stamp.astimezone() if stamp.tzinfo else stamp).date().isoformat()


def _constraint_start(row: Mapping[str, Any]) -> str:
    """The day a row's rule takes effect.

    A retirement is an act, not a condition: its tombstone copies the parent's declared
    dates, so the only record of *when* the athlete ended the rule is the day the tombstone
    was appended. Every other row uses its own declared `since`.
    """
    if row.get("retired"):
        created = row.get("created_at")
        return recorded_day(created) if created else _ALWAYS_IN_FORCE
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


def exposure_symptom(conn, day: str, *, region: str) -> dict | None:
    """The reading that belongs to one loaded exposure.

    A session's response is logged on the session day (any timing) or the next morning.
    "Latest at or before" is the wrong question here: it let one old reading describe
    several exposures, and let a stale clear reading end a sequence it never observed
    (DEC-PROGRAMME-21).
    """
    row = conn.execute(
        "SELECT * FROM symptom_log WHERE region = ? AND logged_on = ? "
        "ORDER BY log_id DESC LIMIT 1",
        (str(region), str(day)),
    ).fetchone()
    if row is not None:
        return dict(row)
    row = conn.execute(
        "SELECT * FROM symptom_log WHERE region = ? AND logged_on = date(?, '+1 day') "
        "AND timing = 'next_morning' ORDER BY log_id DESC LIMIT 1",
        (str(region), str(day)),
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


def symptom_levels_before(conn, *, before: str) -> dict[str, int]:
    """The latest recorded level per region strictly before `before`.

    A symptom level is a persistent state: the row stands until a newer row for the same region
    replaces it. A reporting window needs that carried-in state, otherwise a region that flared
    before the window looks resolved because it has no row inside it.
    """
    rows = conn.execute(
        "SELECT region, level FROM symptom_log WHERE logged_on < ? "
        "ORDER BY logged_on, log_id",
        (str(before),),
    ).fetchall()
    levels: dict[str, int] = {}
    for row in rows:
        levels[str(row["region"])] = int(row["level"])
    return levels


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


def illness_events(conn, *, start: str | None = None,
                   end: str | None = None) -> list[dict]:
    """Illness start/end events, oldest first, optionally bounded by date."""
    clauses, params = [], []
    if start is not None:
        clauses.append("on_date >= ?")
        params.append(str(start))
    if end is not None:
        clauses.append("on_date <= ?")
        params.append(str(end))
    sql = "SELECT * FROM illness_event"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY on_date, created_at, event_id"
    return [dict(row) for row in conn.execute(sql, params)]


def latest_illness_event(conn, on_date: str) -> dict | None:
    """The most recent illness event at or before a date, or None when none exists."""
    row = conn.execute(
        "SELECT * FROM illness_event WHERE on_date <= ? "
        "ORDER BY on_date DESC, created_at DESC, event_id DESC LIMIT 1",
        (str(on_date),),
    ).fetchone()
    return dict(row) if row is not None else None


def last_completed_workout(conn, *, session_type: str, before_date: str) -> dict | None:
    """The most recent completed workout of one type strictly before `before_date`.

    Manually recovered workouts are excluded: their empty plan snapshot is not a
    previous prescription, so role-quality must not read it as one. The recovered
    training still counts through the materialised session/clean_set history.
    """
    row = conn.execute(
        """
        SELECT workout_id, plan_json FROM workout_session
         WHERE session_type = ? AND for_date < ? AND status = 'completed'
           AND provenance <> 'manual_recovery'
         ORDER BY for_date DESC, started_at DESC LIMIT 1
        """,
        (str(session_type), str(before_date)),
    ).fetchone()
    return dict(row) if row is not None else None


def completed_workout_plans(conn, *, session_type: str, before_date: str,
                            limit: int = 52) -> list[dict]:
    """Completed workouts of one type before a date, newest first.

    Manually recovered workouts are excluded for the same reason as
    `last_completed_workout`: an empty recovery snapshot is not a previous plan.
    """
    rows = conn.execute(
        """
        SELECT for_date, plan_json FROM workout_session
         WHERE session_type = ? AND for_date < ? AND status = 'completed'
           AND provenance <> 'manual_recovery'
         ORDER BY for_date DESC, started_at DESC
         LIMIT ?
        """,
        (str(session_type), str(before_date), int(limit)),
    ).fetchall()
    return [dict(row) for row in rows]


def prescription_item_history(conn, *, session_type: str, before_date: str,
                              limit: int = 520) -> list[dict]:
    """Prescribed items of one session type before a date, newest plan first."""
    rows = conn.execute(
        """
        SELECT p.prescription_id, p.for_date, pi.order_index, pi.exercise_id
          FROM prescription p
          JOIN prescription_item pi ON pi.prescription_id = p.prescription_id
         WHERE p.session_type = ? AND p.for_date < ?
         ORDER BY p.for_date DESC, p.created_at DESC, p.prescription_id DESC,
                  pi.order_index ASC
         LIMIT ?
        """,
        (str(session_type), str(before_date), int(limit)),
    ).fetchall()
    return [dict(row) for row in rows]


def last_session_before(conn, *, before: str) -> str | None:
    """The most recent non-voided session date strictly before `before`."""
    row = conn.execute(
        "SELECT MAX(occurred_on) AS last FROM session"
        " WHERE occurred_on < ? AND voided = 0",
        (str(before),),
    ).fetchone()
    return None if row is None or row["last"] is None else str(row["last"])


def measured_override_dates(conn, *, start: str, end: str) -> list[str]:
    """Effective dates of test-derived e1RM overrides in [start, end]."""
    return [
        str(row["effective_from"])
        for row in conn.execute(
            "SELECT effective_from FROM e1rm_override "
            "WHERE source = 'measured' AND effective_from >= ? AND effective_from <= ?",
            (str(start), str(end)),
        )
    ]


def session_dates_between(conn, *, start: str, end: str) -> list[str]:
    """Non-voided session dates in [start, end], ascending."""
    return [
        str(row["occurred_on"])
        for row in conn.execute(
            "SELECT occurred_on FROM session"
            " WHERE occurred_on >= ? AND occurred_on <= ? AND voided = 0",
            (str(start), str(end)),
        )
    ]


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


@lru_cache(maxsize=1024)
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

"""Rolling session-type selection.

The programme chooses one of four canonical session types from recent history instead of
advancing a rigid calendar: squat, hinge, bench+squat or bench+hinge. The target over six
sessions is two squat, two hinge and two bench-emphasis sessions.

When the target is already met, the tie-break rotates to the family seen least recently. A
fixed family order here would repeatedly choose squat after a history with no squat, which is
how three consecutive squat sessions were produced.
"""

from __future__ import annotations

import datetime as dt
import threading
from collections import Counter, OrderedDict
from collections.abc import Mapping
from typing import Any

from strength_coach.prescribe import session_identity, templates
from strength_coach.prescribe.store_view import DocumentView, StoreView
from strength_coach.utils import config_io

SESSION_TYPES = ("squat", "hinge", "bench_squat", "bench_hinge")

#: Owner-facing recovery options when no session identity is available. One list keeps the
#: synchronous 409 and the asynchronous plan-request failure saying the same thing.
NO_SESSION_SUGGESTIONS = (
    "log a current symptom reading for the blocking region",
    "request a minimum session with an explicit session type",
    "train accessories only",
)


class NoSessionAvailable(ValueError):
    """No scheduled identity has an automatically eligible candidate set.

    Subclasses ValueError so existing generic handlers keep working, while callers that care
    can surface the per-session reasons and let the athlete choose an explicit fallback.
    """

    code = "schedule.no_session"

    def __init__(self, for_date: str, reasons: Mapping[str, str] | None = None):
        self.for_date = str(for_date)
        self.reasons = dict(reasons or {})
        detail = "; ".join(
            f"{name}: {reason}"
            for name, reason in sorted(self.reasons.items())
            if reason
        )
        message = f"no session type is available on {self.for_date}"
        if detail:
            message = f"{message} — {detail}"
        super().__init__(message)


def _availability_detail(
    store: StoreView | DocumentView, before: str | None = None
) -> dict[str, tuple[bool, str]]:
    """Availability with the first blocking reason, from the same authoritative checks."""
    from strength_coach.prescribe import generator, templates

    day = str(before or dt.date.today().isoformat())
    if before is not None and store.resolver_settings.enabled:
        return generator.session_availability(store.conn, day, store=store)
    out: dict[str, tuple[bool, str]] = {}
    for session_type in SESSION_TYPES:
        template = templates.SessionTemplate.from_document(
            session_type, store.config.session_types,
            collections_document=store.config.collections,
            entities=(store.taxonomy.entities if store.taxonomy is not None else None),
            patterns_document=store.config.patterns,
        )
        primary = template.main_slot.default_exercise if template.main_slot else None
        if not primary:
            out[session_type] = (True, "")
            continue
        report = store.constraints([primary])
        reason = "; ".join(text for _exercise, text in report.vetoes)
        out[session_type] = (not report.vetoes, reason)
    return out


def availability(conn, before: str | None = None) -> dict[str, dict[str, Any]]:
    """Read-only per-identity availability, blocking reason and main-lift fallback."""
    day = str(before or dt.date.today().isoformat())
    store = StoreView.from_connection(conn, day)
    detail = _availability_detail(store, before)
    mains: dict[str, bool] = {}
    if any(not available for available, _reason in detail.values()):
        from strength_coach.prescribe import generator

        mains = generator.main_lift_availability(conn, day)
    return {
        session_type: {
            "available": available,
            "reason": reason or None,
            "main_lift_available": mains.get(session_type),
            "modified_possible": bool(
                not available and mains.get(session_type)
            ),
        }
        for session_type, (available, reason) in detail.items()
    }


def _availability(store: StoreView | DocumentView, before: str | None = None) -> dict[str, bool]:
    """Session-type availability, from the resolver when enabled."""
    from strength_coach.prescribe import generator, templates

    if before is not None and store.resolver_settings.enabled:
        return generator.available_session_types(store.conn, before, store=store)

    out: dict[str, bool] = {}
    for session_type in SESSION_TYPES:
        template = templates.SessionTemplate.from_document(
            session_type, store.config.session_types,
            collections_document=store.config.collections,
            entities=(store.taxonomy.entities if store.taxonomy is not None else None),
            patterns_document=store.config.patterns,
        )
        primary = template.main_slot.default_exercise if template.main_slot else None
        if not primary:
            out[session_type] = True
            continue
        out[session_type] = not store.constraints([primary]).vetoes
    return out


def _targets(available: set[str], rotation: templates.Rotation) -> dict[str, int]:
    """Keep the window's family targets and redistribute unavailable families."""
    counts = {
        family: rotation.targets[family] if family in available else 0
        for family in rotation.families
    }
    missing = sum(rotation.targets.values()) - sum(counts.values())
    ordered = [family for family in rotation.families if family in available]
    if not ordered:
        raise ValueError("no schedule family is available under the stored constraints")
    for index in range(missing):
        counts[ordered[index % len(ordered)]] += 1
    return counts


def _choose_family(
    recent: list[str], targets: dict[str, int], rotation: templates.Rotation
) -> str:
    """Pick the emphasis family, with least-recent rotation on a target tie."""
    order = rotation.families
    available = {family for family, count in targets.items() if count > 0}
    if not recent:
        return min(available, key=order.index)

    counts: Counter[str] = Counter()
    last_seen: dict[str, int] = {}
    last_family = None
    for index, value in enumerate(recent):
        family = session_identity.rotation_family(value, rotation.family_of)
        if family is None:
            continue
        counts[family] += 1
        last_seen[family] = index
        last_family = family

    # Prefer the next family in the rotation while it still has a deficit. This is what
    # keeps the rhythm rather than always taking the largest gap.
    if last_family is not None:
        successor = order[(order.index(last_family) + 1) % len(order)]
        if targets.get(successor, 0) > counts.get(successor, 0):
            return successor

    # If the successor has no remaining deficit, rotate rather than taking the largest
    # deficit: history can already be over target for a family, and a max-deficit rule would
    # then avoid it for many sessions. Least-recent keeps the emphasis cycle moving.
    return min(
        (family for family in order if targets.get(family, 0) > 0),
        key=lambda family: last_seen.get(family, -1),
    )


def _session_in_family(
    recent: list[str], family: str, rotation: templates.Rotation
) -> str:
    """Which of a family's sessions comes next: they alternate."""
    members = [name for name in SESSION_TYPES if rotation.family_of[name] == family]
    if len(members) == 1:
        return members[0]
    last = next((value for value in reversed(recent) if value in members), None)
    if last is not None:
        return members[(members.index(last) + 1) % len(members)]
    # None yet: start with the one supporting the session trained least.
    return min(members, key=lambda name: recent.count(rotation.supports[name]))


def _schedule_stamp(conn, config_stamp: tuple[int, ...] | None = None):
    """Database and config stamp that makes a per-connection schedule cache safe.

    `config_stamp` is supplied by the core-boundary path, which holds the template and policy
    documents as data and must not read a file. When it is None the stamp is read from the
    shipped config files, which is what every other caller wants.
    """
    try:
        data_version = int(conn.execute("PRAGMA data_version").fetchone()[0])
    except Exception:
        data_version = -1
    try:
        changes = int(conn.total_changes)
    except Exception:
        changes = -1
    if config_stamp is not None:
        return data_version, changes, tuple(config_stamp)
    return data_version, changes, config_io.source_stamp(
        ("session_types", "template_resolver")
    )


#: Choices are shared across connections by database identity and the same stamp that guarded
#: the old per-connection cache. Keying on the connection made every HTTP request (each opens
#: a new one) recompute the full history scan, which is seconds on the production database.
_SCHEDULE_CACHE: OrderedDict[tuple[Any, ...], str] = OrderedDict()
_SCHEDULE_CACHE_LOCK = threading.Lock()
_SCHEDULE_CACHE_MAX = 64


def _database_key(conn) -> str:
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except Exception:
        return ""
    if rows and rows[0][2]:
        return str(rows[0][2])
    # In-memory databases have no stable identity across connections; cache per call instead.
    return ""


_AVAILABILITY_CACHE: OrderedDict[tuple[Any, ...], dict[str, bool]] = OrderedDict()
_AVAILABILITY_CACHE_LOCK = threading.Lock()
_AVAILABILITY_CACHE_MAX = 64


def _availability_cached(store: StoreView | DocumentView, before: str | None) -> dict[str, bool]:
    """Availability per database revision and date.

    A report asks for the next type once per projected session, and every date-key miss rebuilt
    the full rule context. One computation per revision and date is enough; a writer or config
    edit changes the stamp. In-memory databases have no cross-connection identity and stay
    uncached.
    """
    database = _database_key(store.conn) if store.conn is not None else None
    if not database or before is None:
        return _availability(store, before)
    data_version, changes, config_stamp = _schedule_stamp(store.conn)
    key = (database, before, data_version, changes, config_stamp)
    with _AVAILABILITY_CACHE_LOCK:
        cached = _AVAILABILITY_CACHE.get(key)
        if cached is not None:
            _AVAILABILITY_CACHE.move_to_end(key)
            return cached
        value = _availability(store, before)
        _AVAILABILITY_CACHE[key] = value
        _AVAILABILITY_CACHE.move_to_end(key)
        while len(_AVAILABILITY_CACHE) > _AVAILABILITY_CACHE_MAX:
            _AVAILABILITY_CACHE.popitem(last=False)
        return value


def next_session_type(
    conn, before: str, *, prior_types=(), config_stamp: tuple[int, ...] | None = None,
) -> str:
    """Choose the next type from recent training days plus any forecast choices."""
    return next_session_type_from_store(
        StoreView.from_connection(conn, before), before,
        prior_types=prior_types, config_stamp=config_stamp,
    )


def next_session_type_from_store(
    store: StoreView | DocumentView, before: str, *, prior_types=(),
    config_stamp: tuple[int, ...] | None = None,
) -> str:
    """Choose the next type from recent training days plus any forecast choices.

    Results are memoised across connections by database identity, SQLite's data version, the
    connection's write count and the template/policy config stamp. A writer or config edit
    changes the key; within one database revision every request reuses the same choice.

    `config_stamp` lets the core-boundary path supply the stamp from its injected documents
    instead of the shipped files, so the engine reads no file. Callers that pass nothing keep
    the file-mtime behaviour.
    """
    prior = tuple(str(item) for item in prior_types)
    database = _database_key(store.conn) if store.conn is not None else None
    if not database:
        return _next_session_type_uncached(store, before, prior_types=prior)
    data_version, changes, config_stamp = _schedule_stamp(store.conn, config_stamp)
    key = (database, before, prior, data_version, changes, config_stamp)
    with _SCHEDULE_CACHE_LOCK:
        cached = _SCHEDULE_CACHE.get(key)
        if cached is not None:
            _SCHEDULE_CACHE.move_to_end(key)
            return cached
        value = _next_session_type_uncached(store, before, prior_types=prior)
        _SCHEDULE_CACHE[key] = value
        _SCHEDULE_CACHE.move_to_end(key)
        while len(_SCHEDULE_CACHE) > _SCHEDULE_CACHE_MAX:
            _SCHEDULE_CACHE.popitem(last=False)
        return value


def _next_session_type_uncached(store: StoreView | DocumentView, before: str, *, prior_types=()) -> str:
    """Uncached rolling-session choice used by the memoised public entry point."""
    rotation = templates.rotation_policy(
        store.config.session_types if store.config is not None else None
    )
    days = store.training_days(end=before, with_exercises=False)
    recent = [
        str(day["planned_type"]) for day in days
        if day.get("planned_type") and day.get("planned_type") != "mixed"
    ][-rotation.window_sessions:]
    recent.extend(str(item) for item in prior_types)

    availability = _availability_cached(store, before)

    def families_of(eligible: Mapping[str, bool]) -> set[str]:
        return {
            rotation.family_of[name] for name in SESSION_TYPES if eligible.get(name)
        }

    available_families = families_of(availability)
    if not available_families:
        # No identity covers every required pattern. Keep the lower-body session the athlete
        # can still train: any family whose main lift is eligible may proceed with the blocked
        # support slots omitted (the resolver records that as injury_modified). Only when no
        # main lift at all is eligible does scheduling fail.
        from strength_coach.prescribe import generator

        mains = generator.main_lift_availability(store.conn, before, store=store)
        available_families = families_of(mains)
        if not available_families:
            detail = _availability_detail(store, before)
            raise NoSessionAvailable(
                before, {name: reason for name, (_ok, reason) in detail.items()}
            )
    targets = _targets(available_families, rotation)
    family = _choose_family(recent, targets, rotation)
    return _session_in_family(recent, family, rotation)

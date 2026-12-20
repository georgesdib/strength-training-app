"""Plan validity: Europe/London expiry and the settings/config fingerprint.

Phase 1 of strength-app#5. A ready iOS-issued plan stays startable until the later of
``ready_at + 1h`` and 22:00 Europe/London on its ``for_date`` (stored as UTC), so a plan
pre-generated at 02:00 is still the day's plan in the evening and a late-evening plan keeps
a full hour even past midnight. The fixed ``issued_plan_ttl_seconds`` lifetime is retired:
``plan_expires_at`` on the row is the only expiry the client consumes.

Validity is separate from expiry. Each issued plan carries a fingerprint of the effective
plan-affecting inputs for its ``for_date``; when those inputs change the live plan is
superseded (never deleted, never regenerated) and the athlete requests a new one through
the ordinary flow. The fingerprint covers, in order:

* ``PLAN_GENERATOR_VERSION`` — bump this when generator/rules *code* changes in a way the
  config documents below cannot express. Config and rules-document edits are caught by
  the bundle hash and need no bump.
* The resolved settings registry for ``for_date`` (every key except ``cardio.*``, which
  only feeds cardio metrics display and never a strength prescription) plus the volume
  budget snapshot. This is the same effective-settings surface ``settings_profile.state``
  exposes; a no-op save therefore does not invalidate.
* The athlete-profile fields the prescription reads (competition date, sessions target,
  session-minute cap, block start, volume-budget switch, main-lift policy, exposure trim).
* The parsed config bundle and catalogue inputs the build reads (thresholds, volume,
  schemes, session types, programme rules, resolver policy, taxonomy, demands, …).

History, readiness and logged workouts are deliberately absent: logging today's workout
or recording readiness after issue must not invalidate the day's plan. A constraint
recorded after issue is handled by the existing start-time veto, not by this fingerprint.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from typing import Any
from zoneinfo import ZoneInfo

from strength_coach import settings_profile
from strength_coach.prescribe import gather
from strength_coach.store import ios_workflow, queries

LONDON = ZoneInfo("Europe/London")

# Bump when generator/rules code changes plan output in a way the hashed config documents
# cannot express (new selection logic, changed set arithmetic, …). Pure refactors and
# config-document edits do not need a bump; the bundle hash covers the documents.
PLAN_GENERATOR_VERSION = "1"

# The evening floor: a plan for a date stays startable until 22:00 London that day, and a
# plan that becomes ready after 21:00 still gets a full hour from ready_at.
PLAN_DAY_END_HOUR = 22
PLAN_MINIMUM_LIFETIME = dt.timedelta(hours=1)

# Registry prefixes that never reach a strength prescription.
_NON_PLAN_REGISTRY_PREFIXES = ("cardio.",)

# Athlete-profile columns the prescription reads (see prescribe/engine.py,
# prescribe/volume_budget.py, prescribe/top_set.py). Identity/effective-date columns are
# excluded so re-saving the same profile does not invalidate.
_PROFILE_PLAN_FIELDS = (
    "competition_date",
    "sessions_per_week_target",
    "max_session_minutes",
    "block_start_date",
    "volume_budget_enabled",
    "main_lift_policy",
    "exposure_trim_enabled",
)


def london_today(now: dt.datetime | None = None) -> dt.date:
    """Today's date in Europe/London, the timezone plan dates are defined in."""
    instant = now if now is not None else dt.datetime.now(dt.UTC)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=dt.UTC)
    return instant.astimezone(LONDON).date()


def plan_expires_at(ready_at: dt.datetime, for_date: str | dt.date) -> dt.datetime:
    """Expiry for a plan that became ready at ``ready_at`` for ``for_date`` (UTC).

    The later of ``ready_at + 1h`` and 22:00 Europe/London on ``for_date``. The 22:00
    floor is a London wall-clock time, so its UTC instant shifts across BST/GMT; the
    one-hour floor is elapsed time and may carry a late-evening plan past midnight.
    """
    ready = ready_at if ready_at.tzinfo is not None else ready_at.replace(tzinfo=dt.UTC)
    day = dt.date.fromisoformat(for_date) if isinstance(for_date, str) else for_date
    day_end = dt.datetime(
        day.year, day.month, day.day, PLAN_DAY_END_HOUR, tzinfo=LONDON
    ).astimezone(dt.UTC)
    return max(ready.astimezone(dt.UTC) + PLAN_MINIMUM_LIFETIME, day_end)


def _canonical(value: Any) -> Any:
    """JSON-able canonical form: mappings sorted by key, dataclasses as field maps."""
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: _canonical(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, Mapping):
        return {str(key): _canonical(value[key]) for key in sorted(value, key=str)}
    if isinstance(value, (list, tuple)):
        return [_canonical(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _fingerprint_payload(conn, for_date: str) -> dict[str, Any]:
    """The effective plan-affecting inputs for ``for_date`` that the fingerprint hashes."""
    state = settings_profile.state(conn, for_date)
    registry = {
        key: value
        for key, value in state["resolved"].items()
        if not str(key).startswith(_NON_PLAN_REGISTRY_PREFIXES)
    }
    profile = dict(queries.athlete_profile(conn, as_of=for_date) or {})
    return {
        "generator_version": PLAN_GENERATOR_VERSION,
        "registry": registry,
        "budget": state["budget"],
        "athlete_profile": {name: profile.get(name) for name in _PROFILE_PLAN_FIELDS},
        "config_bundle": gather.load_config_bundle(),
        "catalogue": gather.catalogue_inputs(),
    }


def fingerprint(conn, for_date: str) -> str:
    """SHA-256 of the effective plan-affecting inputs for ``for_date``.

    Computed from the same documents and resolved settings a build for that date reads,
    so a settings save, a config-document edit or a generator-version bump all change it,
    while history/readiness/workout writes leave it untouched.
    """
    encoded = json.dumps(
        _canonical(_fingerprint_payload(conn, for_date)),
        sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def row_is_valid(conn, row) -> bool:
    """True when a live plan row's stored fingerprint still matches effective inputs.

    A row issued before fingerprints existed (NULL) cannot prove its inputs, so it is
    treated as invalid and superseded on first comparison; the athlete re-requests once
    after the upgrade. Consumed rows are history and are never compared here.
    """
    try:
        stored = row["validity_fingerprint"]
    except (KeyError, IndexError):
        stored = None
    if not stored:
        return False
    return str(stored) == fingerprint(conn, str(row["for_date"]))


def supersede_if_invalid(
    conn, row, *, at_iso: str | None = None, allow_missing: bool = False,
) -> bool:
    """Supersede one live row whose fingerprint no longer matches; True if superseded.

    Supersession is the only invalidation write: the row is kept for authorisation and
    audit, and nothing is regenerated. Queued/building rows are superseded too, so the
    worker's guarded publish discards a build whose inputs changed underneath it.
    ``allow_missing`` is the worker's legacy path: a queued row issued before fingerprints
    existed still builds (the build reads current inputs) and is stamped at publish,
    while a ready legacy row cannot prove its inputs and is superseded on comparison.
    """
    if row["consumed_at"] is not None or row["superseded_at"] is not None:
        return False
    try:
        stored = row["validity_fingerprint"]
    except (KeyError, IndexError):
        stored = None
    if allow_missing and not stored:
        return False
    if row_is_valid(conn, row):
        return False
    cursor = conn.execute(
        "UPDATE ios_issued_plan SET superseded_at = ? "
        "WHERE issued_plan_id = ? AND consumed_at IS NULL AND superseded_at IS NULL",
        (at_iso or ios_workflow.now_iso(), str(row["issued_plan_id"])),
    )
    return int(cursor.rowcount) == 1


def invalidate_live_plans(conn, *, at_iso: str | None = None) -> int:
    """Supersede every live plan whose fingerprint changed; return how many.

    Called after a settings save so invalidation is immediate rather than waiting for the
    next read. Only live (unconsumed, unsuperseded) rows are considered, and each is
    compared against the effective inputs for its own ``for_date`` — a save effective
    tomorrow therefore leaves today's plan alone. No plan is regenerated.
    """
    rows = conn.execute(
        "SELECT * FROM ios_issued_plan "
        "WHERE consumed_at IS NULL AND superseded_at IS NULL "
        "  AND status IN ('queued', 'building', 'ready')"
    ).fetchall()
    at = at_iso or ios_workflow.now_iso()
    return sum(
        1 for row in rows if supersede_if_invalid(conn, dict(row), at_iso=at)
    )

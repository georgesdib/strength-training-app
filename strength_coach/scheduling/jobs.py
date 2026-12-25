"""The app-owned background jobs and their schedules.

Each job has one handler and one calendar function. The calendar is the safety pass that
catches missed triggers; event triggers and retries live in the job's pending time. The
daily plan pre-generation is the only job whose schedule is the product feature itself.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from strength_coach.scheduling import settings as schedule_settings
from strength_coach.scheduling import store
from strength_coach.store import db

LONDON = ZoneInfo("Europe/London")
ANALYTICS_BATCH_SIZE = 200
ANALYTICS_MAX_BATCHES = 1


@dataclass(frozen=True)
class JobOutcome:
    """A handler's result: an optional follow-up time and an operator-safe detail."""

    follow_up_at: dt.datetime | None = None
    detail: str = ""


@dataclass(frozen=True)
class JobSpec:
    """A job's identity, execution handler and calendar safety occurrence."""

    key: str
    handler: Callable[[sqlite3.Connection, dt.datetime], JobOutcome]
    next_calendar: Callable[[dt.datetime], dt.datetime]
    uses_cpu_slot: bool = True


def _next_daily(now: dt.datetime, hour: int, minute: int) -> dt.datetime:
    """The next London wall-clock occurrence strictly after now.

    A spring-forward target in the nonexistent 01:xx hour resolves through zoneinfo with the
    pre-transition offset, so it fires once at the shifted valid instant (for example 02:30
    BST for a 01:30 setting). An autumn repeated hour uses its first occurrence. Either way
    the job fires once that day; 01:xx is accepted rather than refused.
    """
    local = now.astimezone(LONDON)
    target = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= local:
        target += dt.timedelta(days=1)
    return target.astimezone(dt.UTC)


def next_analytics_calendar(now: dt.datetime) -> dt.datetime:
    """Daily safety occurrence for derived analytics (event triggers are primary)."""
    return _next_daily(
        now, *schedule_settings.parse_time_of_day(
            schedule_settings.DEFAULT_TIMES[store.JOB_ANALYTICS]
        ),
    )


def next_cardio_calendar(now: dt.datetime) -> dt.datetime:
    """Daily safety occurrence for cardio linking (event triggers are primary)."""
    return _next_daily(
        now, *schedule_settings.parse_time_of_day(
            schedule_settings.DEFAULT_TIMES[store.JOB_CARDIO_LINK]
        ),
    )


def next_pregen_calendar(now: dt.datetime) -> dt.datetime:
    """The 02:00 Europe/London plan pre-generation occurrence."""
    return _next_daily(
        now, *schedule_settings.parse_time_of_day(
            schedule_settings.DEFAULT_TIMES[store.JOB_PLAN_PREGENERATION]
        ),
    )


def next_calendar_for(conn, job_key: str, now: dt.datetime) -> dt.datetime:
    """The next configured daily occurrence for one built-in job."""
    hour, minute = schedule_settings.parse_time_of_day(
        schedule_settings.configured_time(conn, job_key)
    )
    return _next_daily(now, hour, minute)


def run_analytics(conn: sqlite3.Connection, now: dt.datetime) -> JobOutcome:
    """Build one bounded analytics batch, resuming or backing off on the family state."""
    from strength_coach.analytics import core as derived_core

    state = derived_core.build(
        conn, batch_size=ANALYTICS_BATCH_SIZE,
        max_batches=ANALYTICS_MAX_BATCHES,
    )
    if state.get("ready"):
        return JobOutcome(detail="ready")
    if state.get("quarantined"):
        return JobOutcome(detail="quarantined")
    retry_at = state.get("next_retry_at")
    if retry_at:
        return JobOutcome(
            follow_up_at=store.parse(str(retry_at)), detail="family retry",
        )
    return JobOutcome(
        follow_up_at=now + dt.timedelta(seconds=1),
        detail=f"running:{state.get('status', 'unknown')}",
    )


def run_cardio_link(conn: sqlite3.Connection, now: dt.datetime) -> JobOutcome:
    """Run one idempotent linking pass and follow any per-workout retry time."""
    from strength_coach.features import cardio_link

    candidates, deferred = cardio_link.evaluate(conn)
    linked = cardio_link.write_links(conn, candidates)
    retry_at = cardio_link.earliest_retry_at(conn)
    follow_up = retry_at if retry_at is not None and retry_at > now else None
    return JobOutcome(
        follow_up_at=follow_up,
        detail=f"linked={linked} deferred={len(deferred)}",
    )


def run_plan_pregeneration(conn: sqlite3.Connection, now: dt.datetime) -> JobOutcome:
    """Ensure today's plan per active pairing and wake the plan dispatcher to build it."""
    from strength_coach.web import ios_plan_worker, plan_requests

    results = plan_requests.ensure_todays_plans(conn, now=now)
    created = sum(1 for result in results if result.get("action") == "created")
    if created:
        ios_plan_worker.wake()
    return JobOutcome(detail=f"pairings={len(results)} created={created}")


def reset_domain_state(conn: sqlite3.Connection, job_key: str) -> None:
    """Clear the domain-specific retry/quarantine state for an operator retry.

    The scheduler's job row has its own gate; a failed analytics family or poison cardio
    workout keeps a second gate in domain state. `jobs retry` clears both so the next run
    can actually make progress.
    """
    if job_key == store.JOB_ANALYTICS:
        from strength_coach.analytics import core as derived_core

        with db.transaction(conn):
            conn.execute(
                "UPDATE analytics_build SET quarantine = 0, next_retry_at = NULL, "
                "  attempt_count = 0, status = CASE WHEN status = 'failed' THEN 'pending' "
                "  ELSE status END WHERE family = ?",
                (derived_core.CORE_SPEC.family,),
            )
    elif job_key == store.JOB_CARDIO_LINK:
        with db.transaction(conn):
            conn.execute("DELETE FROM cardio_link_attempt")


JOB_SPECS: dict[str, JobSpec] = {
    store.JOB_ANALYTICS: JobSpec(
        key=store.JOB_ANALYTICS,
        handler=run_analytics,
        next_calendar=next_analytics_calendar,
        uses_cpu_slot=True,
    ),
    store.JOB_CARDIO_LINK: JobSpec(
        key=store.JOB_CARDIO_LINK,
        handler=run_cardio_link,
        next_calendar=next_cardio_calendar,
        uses_cpu_slot=True,
    ),
    store.JOB_PLAN_PREGENERATION: JobSpec(
        key=store.JOB_PLAN_PREGENERATION,
        handler=run_plan_pregeneration,
        next_calendar=next_pregen_calendar,
        uses_cpu_slot=False,
    ),
}

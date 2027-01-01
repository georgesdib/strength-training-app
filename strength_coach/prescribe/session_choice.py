"""Which session a build is for, shared by every entry point that schedules one.

Flag-on the Rust core chooses (``--schedule-only``, issue #157 B2/B3) and any failure raises
``ResolverBuildError``. Flag-off the Python scheduler decides, as before.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from strength_coach.prescribe import minimum_session, schedule, time_fit
from strength_coach.prescribe.resolver_settings import ResolverSettings


@dataclass(frozen=True)
class SessionChoice:
    """The scheduled session type, or the accessory-only fallback and why."""

    session_type: str
    #: Fill target of the accessory-only fallback; ``None`` for a scheduled session.
    target_minutes: int | None = None
    #: Why identities are unavailable, per identity.
    reasons: Mapping[str, str] = field(default_factory=dict)

    @property
    def accessory_fallback(self) -> bool:
        return self.target_minutes is not None


def choose(conn, for_date: str, *, accessory_fallback: bool = True) -> SessionChoice:
    """Schedule ``for_date``.

    With no eligible main lift the answer is the accessory-only session (DEC-RESOLVER-41),
    unless ``accessory_fallback`` is off, where ``NoSessionAvailable`` is raised instead.
    """
    if ResolverSettings.load(conn, for_date).rust_enabled:
        from strength_coach.prescribe import rust_prescriber

        choice = rust_prescriber.schedule_session(conn, for_date=for_date)
        if choice.accessory_fallback and not accessory_fallback:
            raise schedule.NoSessionAvailable(for_date, choice.reasons)
        return choice
    try:
        return SessionChoice(schedule.next_session_type(conn, for_date))
    except schedule.NoSessionAvailable as exc:
        if not accessory_fallback:
            raise
        return SessionChoice(
            minimum_session.ACCESSORY_SESSION_TYPE,
            target_minutes=minimum_session.fallback_target_minutes(
                required_minutes=time_fit.required_target(conn, for_date),
            ),
            reasons=exc.reasons,
        )

"""App-owned background job scheduling.

The store module owns the durable due-state; the worker module owns the one in-process
thread that consumes it. This package deliberately does not import the worker at module
load, so write paths can record a trigger without importing the web server.
"""

from __future__ import annotations

from strength_coach.scheduling.store import (
    ALL_JOBS,
    JOB_ANALYTICS,
    JOB_CARDIO_LINK,
    JOB_DELOAD_CACHE_WARM,
    JOB_PLAN_PREGENERATION,
    trigger,
)

__all__ = [
    "ALL_JOBS",
    "JOB_ANALYTICS",
    "JOB_CARDIO_LINK",
    "JOB_DELOAD_CACHE_WARM",
    "JOB_PLAN_PREGENERATION",
    "trigger",
]

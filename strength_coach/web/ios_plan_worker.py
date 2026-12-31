"""R7 plan-request worker: one bounded dispatcher over the database queue.

The queue is the `ios_issued_plan` table, not memory. A request survives an app exit, a server
restart and a lost response because it is a row; the dispatcher only decides which row to build
next. There is exactly one dispatcher thread per process and it builds at most one request at a
time, because it holds the same `_CPU_JOB_SLOTS` semaphore the web forecast and resolver preview
use. A thread per request would park an unbounded number of threads on a bounded resource, which
is the failure mode this module exists to avoid (https://github.com/georgesdib/strength-app/blob/main/docs/contracts/IOS-R7-CONTRACT.md §4.4).

The slot is passed in by the caller so this module never imports the web server (which imports
this module).
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import logging
import os
import sys
import threading
import time
from typing import Any

from strength_coach import plan_validity, settings_profile
from strength_coach.features import deload as deload_feature
from strength_coach.features import injury_signal
from strength_coach.prescribe import build_prescription, catalogue
from strength_coach.prescribe import minimum_session as minimum_session_mod
from strength_coach.prescribe import schedule as schedule_mod
from strength_coach.prescribe.time_fit import SessionTargetRequired, required_target
from strength_coach.store import db, ios_workflow

LOGGER = logging.getLogger(__name__)

DISPATCHER_NAME = "ios-plan-dispatcher"
IDLE_WAIT_SECONDS = 2.0

_dispatcher_lock = threading.Lock()
_dispatcher: _Dispatcher | None = None


def wake() -> None:
    """Tell the dispatcher there is new work (or, on launch, that it should look again)."""
    with _dispatcher_lock:
        dispatcher = _dispatcher
    if dispatcher is not None:
        dispatcher.wake.set()


class PlanNotExecutable(Exception):
    """A recorded constraint forbids part of the session that would be built.

    Raised instead of publishing: a plan the athlete cannot start must not be issued as
    `ready`. The client gets a `constraint_veto` failure naming the items, at the moment it
    asked, rather than a plan plus a refusal later (DEC-STATE-04).
    """

    def __init__(self, vetoes: tuple[str, ...]):
        self.vetoes = vetoes
        super().__init__(", ".join(vetoes))


def _serialize_plan(prescription) -> dict:
    """Use the one serialiser the web UI and the Phase 2 route already share.

    Imported lazily: `web.server` imports this module, so a module-level import would cycle.
    """
    from strength_coach.web.server import prescription_dict

    return prescription_dict(prescription)


def _decision_from(data: Any):
    if not isinstance(data, dict):
        return None
    return deload_feature.DeloadDecision(
        reason=str(data.get("reason") or ""),
        trigger=str(data.get("trigger") or ""),
        block_week=data.get("block_week"),
        event_id=data.get("event_id"),
        schedule_anchor=data.get("schedule_anchor"),
        window_starts_on=data.get("window_starts_on"),
        window_ends_on=data.get("window_ends_on"),
        owner_decision=data.get("owner_decision"),
        owner_decision_id=data.get("owner_decision_id"),
    )


def _log_phase(issued_plan_id: str, phase: str, elapsed: float) -> None:
    """Write one plan-build phase timing line to the server log.

    The root logger has only the in-memory UI buffer and no stream handler (the same reason
    `web.server._error` prints), so a timing line has to go straight to stderr to reach the
    journal. One line per phase, prefixed with the request id, makes a slow build followable
    with `grep plan-build` without adding anything to the athlete-facing payload.
    """
    print(
        f"plan-build {issued_plan_id} phase={phase} ms={int(elapsed * 1000)}",
        file=sys.stderr,
        flush=True,
    )


def build_plan(conn, row) -> tuple[str, str, str | None]:
    """Build one request through the shared deterministic path. No new calculation."""
    issued_plan_id = str(row["issued_plan_id"])
    clock = time.perf_counter()

    def mark(phase: str) -> None:
        """Log the duration of the phase that just finished and restart the phase clock."""
        nonlocal clock
        now = time.perf_counter()
        _log_phase(issued_plan_id, phase, now - clock)
        clock = now

    settings = ios_workflow.load_settings(row)
    inputs = ios_workflow.load_build_inputs(row)
    for_date = str(row["for_date"])
    requested = str(row["requested_session_type"] or "auto")
    mark("inputs")
    accessory_fallback = False
    try:
        session_type = (
            schedule_mod.next_session_type(conn, for_date)
            if requested in ("", "auto") else requested
        )
    except schedule_mod.NoSessionAvailable:
        # No main lift is eligible at all; keep a safe accessory-only session instead of
        # failing the request (DEC-RESOLVER-41).
        session_type = minimum_session_mod.ACCESSORY_SESSION_TYPE
        accessory_fallback = True
    mark("schedule")

    # The build derives the deload (issue #125): reactive triggers are
    # re-evaluated from live facts, the scheduled side derives from the
    # raw schedule rows frozen into the request so a later owner choice
    # cannot change a plan already being built. An accepted scheduled
    # decision applies the full deload, which subsumes a local reactive
    # scope; only one decision reaches the reducer.
    resolved = settings_profile.feature_settings(conn, for_date)
    mark("settings")
    frozen_schedule = inputs.get("deload_schedule")
    if isinstance(frozen_schedule, dict):
        deload_context = deload_feature.DeloadContext(
            presentation="issuance",
            issuance_id=issued_plan_id,
            frozen_schedule=frozen_schedule,
        )
    else:
        # Queued before the frozen-rows freeze: the snapshot's owner
        # decision rides as the pending overlay over the live schedule.
        scheduled = _decision_from(inputs.get("scheduled_deload"))
        deload_context = deload_feature.DeloadContext(
            presentation="issuance",
            issuance_id=issued_plan_id,
            pending_owner_decision=(
                scheduled.owner_decision if scheduled is not None else None
            ),
            pending_event_id=scheduled.event_id if scheduled is not None else None,
        )
    mark("deload")

    target_minutes = (
        minimum_session_mod.fallback_target_minutes(
            resolved.minimum_session,
            required_minutes=required_target(conn, for_date),
        )
        if accessory_fallback else settings.get("minimum_target_minutes")
    )
    # MOD-ILL-001: an active illness episode never builds a normal session unless the athlete
    # explicitly chose "train normally". The recovery shape is the fixed-template minimum
    # session (reduced volume, no top set); the athlete still chose to train, so this is not a
    # hidden rest, and it must not depend on the optional resolver.
    recovery = bool(inputs.get("illness_recovery", False))
    prescription = build_prescription(
        conn,
        for_date=for_date,
        session_type=session_type,
        minimum_session=bool(settings.get("minimum_session", False)) or recovery,
        minimum_target_minutes=(
            int(target_minutes) if target_minutes not in (None, "") else None
        ),
        deload_context=deload_context,
        drop_confirmed=bool(inputs.get("drop_confirmed", False)),
        top_set_intent="off" if recovery else settings.get("top_set_intent"),
        # MOD-TECH-001: a per-session request frozen into the plan at build time. The phone
        # sends the boolean only; the web UI's pattern scope is not exposed there.
        technique_throttle=bool(settings.get("technique_throttle", False)),
        # Exact load catalogue (issue #137): iOS issuance is the
        # only build that requests one. Flag-on the Rust resolver
        # returns it in the same call; flag-off this is ignored
        # and the Python v1 builder below runs as before.
        request_load_catalogue=True,
    )
    mark("prescribe")
    if accessory_fallback:
        active = list(injury_signal.compute(conn, for_date).active_regions)
        prescription = dataclasses.replace(
            prescription,
            notes={
                **prescription.notes,
                "injury_modified": {
                    "applied": True,
                    "label": "Injury-modified accessory session",
                    "cause": "injury" if active else "mixed",
                    "fallback": "accessory_only",
                    "requested_session_type": requested,
                    "omitted_slots": [],
                    "omitted_required_patterns": [],
                    "active_regions": active,
                    "target_minutes": target_minutes,
                    "reason": "no full session type is available",
                },
            },
            warnings=prescription.warnings + (
                "accessory-only session: no full session type is available",
            ),
        )
    if recovery:
        started_on = str(inputs.get("illness_started_on") or "")
        prescription = dataclasses.replace(
            prescription,
            warnings=prescription.warnings + (
                f"MOD-ILL-001: illness recovery session (episode from {started_on}); "
                "reduced volume, no top set",
            ),
            notes={
                **prescription.notes,
                "illness": {"rule": "MOD-ILL-001", "recovery": True,
                            "started_on": started_on},
            },
        )
    if prescription.constraint_vetoes:
        # The engine already refuses to route around a vetoed primary lift, and the scheduler
        # avoids vetoed families for an automatic request. Reaching here means the athlete
        # asked for this session type and a stored constraint forbids its main lift.
        raise PlanNotExecutable(prescription.constraint_vetoes)
    plan = _serialize_plan(prescription)
    resolved_type = str(plan["session_type"])
    mark("serialize")
    if prescription.catalogue_via_resolver:
        # Flag-on (issue #137): the catalogue came from the same
        # Rust call as the plan — or a typed error did. Best
        # effort: store what arrived, log the error, and never
        # fall back to the Python v1 builder, whose scalar tail
        # is not the forced-substitution decision.
        if prescription.load_catalogue is not None:
            load_catalogue = catalogue.dumps(prescription.load_catalogue)
        else:
            LOGGER.warning(
                "load catalogue omitted for %s: %s",
                row["issued_plan_id"],
                prescription.load_catalogue_error,
            )
            load_catalogue = None
    else:
        try:
            # Flag-off: the Python v1 catalogue, built from the
            # same facts as the plan itself; a failure here must
            # not cost the athlete the plan.
            load_catalogue = catalogue.dumps(
                catalogue.build_catalogue(
                    conn, for_date=for_date, session_type=resolved_type,
                )
            )
        except Exception:  # boundary: the plan is still valid without a catalogue
            LOGGER.warning("load catalogue failed for %s", row["issued_plan_id"])
            load_catalogue = None
    mark("catalogue")
    return (
        json.dumps(plan, separators=(",", ":"), default=str),
        resolved_type,
        load_catalogue,
    )


def _terminalise(conn, issued_plan_id: str, reason: str, at_iso: str) -> None:
    """Record why a request will never be built. Missing/consumed rows need no write."""
    if reason == "superseded":
        ios_workflow.fail_request(
            conn, issued_plan_id, at_iso=at_iso, status=ios_workflow.STATUS_SKIPPED,
            error_code="superseded",
            error_message="a newer request replaced this one",
        )
    elif reason == "expired":
        ios_workflow.fail_request(
            conn, issued_plan_id, at_iso=at_iso, status=ios_workflow.STATUS_SKIPPED,
            error_code="expired",
            error_message="the request was not built before its deadline",
        )


def _remaining_seconds(deadline_iso: str) -> float:
    deadline = datetime.datetime.fromisoformat(str(deadline_iso))
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=datetime.UTC)
    return (deadline - ios_workflow.now()).total_seconds()


def drain_once(db_path=None, slot: threading.Semaphore | None = None) -> bool:
    """Process at most one eligible request; True when a row was handled.

    Tests call this directly so they never depend on the thread's timing. The real dispatcher
    calls it in a loop.
    """
    semaphore = slot if slot is not None else threading.Semaphore(1)
    with db.Store(db_path) as store:
        conn = store.connection
        at = ios_workflow.now_iso()
        ios_workflow.terminalise_stale(conn, at)
        row = ios_workflow.select_next_request(conn, at)
        if row is None:
            return False
        issued_plan_id = str(row["issued_plan_id"])

        # Check #1: before touching the shared CPU slot. A request that is no longer eligible
        # must never reach the resolver, which is the expensive part.
        reason = ios_workflow.is_eligible(conn, issued_plan_id, at)
        if reason is not None:
            _terminalise(conn, issued_plan_id, reason, at)
            return True

        slot_started = time.perf_counter()
        if not semaphore.acquire(timeout=max(0.0, _remaining_seconds(row["request_expires_at"]))):
            _terminalise(conn, issued_plan_id, "expired", ios_workflow.now_iso())
            return True
        try:
            # The slot is shared with the web forecast and resolver preview; a wait here is
            # queueing, not build cost, so it gets its own line rather than inflating a phase.
            _log_phase(issued_plan_id, "slot", time.perf_counter() - slot_started)
            at = ios_workflow.now_iso()
            # Check #2: the slot may have taken minutes. Re-read everything.
            reason = ios_workflow.is_eligible(conn, issued_plan_id, at)
            if reason is not None:
                _terminalise(conn, issued_plan_id, reason, at)
                return True
            current = ios_workflow.get_plan(conn, issued_plan_id, row["device_id"])
            if current is None:
                return True
            if str(current["for_date"]) != plan_validity.london_today().isoformat():
                # Crossing midnight would build "today's" plan against yesterday's date.
                # Plan dates are Europe/London dates, as at request and expiry time.
                ios_workflow.fail_request(
                    conn, issued_plan_id, at_iso=at, error_code="stale_date",
                    error_message="the request was made on an earlier server date",
                )
                return True
            if plan_validity.supersede_if_invalid(
                conn, current, at_iso=at, allow_missing=True
            ):
                # Inputs changed while queued: do not build a plan the read path would
                # immediately invalidate, and do not regenerate under the new inputs —
                # the athlete's next request does that explicitly.
                _terminalise(conn, issued_plan_id, "superseded", at)
                return True
            if ios_workflow.claim_request(conn, issued_plan_id, at) != 1:
                return True
            fingerprint_before = plan_validity.fingerprint(
                conn, str(current["for_date"])
            )
            build_started = time.perf_counter()
            try:
                plan_json, resolved_type, load_catalogue = build_plan(conn, current)
            except Exception as exc:  # boundary: record a safe code, never a traceback
                code, message = _build_failure(exc)
                details = _build_failure_details(exc)
                _log_phase(
                    issued_plan_id, f"failed:{code}",
                    time.perf_counter() - build_started,
                )
                LOGGER.warning("iOS plan request %s failed: %s", issued_plan_id, code)
                ios_workflow.fail_request(
                    conn, issued_plan_id, at_iso=ios_workflow.now_iso(),
                    error_code=code, error_message=message,
                    error_details=details,
                )
                return True

            ready = ios_workflow.now()
            ready_iso = ios_workflow.iso(ready)
            if plan_validity.fingerprint(conn, str(current["for_date"])) \
                    != fingerprint_before:
                # Settings/config changed mid-build, so the plan may mix inputs. Discard
                # and supersede rather than publish; nothing is regenerated here.
                conn.execute(
                    "UPDATE ios_issued_plan SET superseded_at = ? "
                    "WHERE issued_plan_id = ? AND consumed_at IS NULL "
                    "  AND superseded_at IS NULL",
                    (ready_iso, issued_plan_id),
                )
                _terminalise(conn, issued_plan_id, "superseded", ready_iso)
                return True
            # Later of ready_at + 1h and 22:00 Europe/London on for_date, stored UTC.
            plan_expires_at = ios_workflow.iso(
                plan_validity.plan_expires_at(ready, str(current["for_date"]))
            )
            published = ios_workflow.publish_plan(
                conn,
                issued_plan_id=issued_plan_id,
                plan_json=plan_json,
                resolved_session_type=resolved_type,
                ready_at=ready_iso,
                plan_expires_at=plan_expires_at,
                load_catalogue_json=load_catalogue,
                validity_fingerprint=fingerprint_before,
            )
            if published != 1:
                # Superseded or expired while building: the plan is discarded, never published.
                current = ios_workflow.get_plan(conn, issued_plan_id, row["device_id"])
                if current is not None:
                    if current["superseded_at"] is not None:
                        _terminalise(conn, issued_plan_id, "superseded", ready_iso)
                    elif str(current["request_expires_at"]) <= ready_iso:
                        _terminalise(conn, issued_plan_id, "expired", ready_iso)
            _log_phase(issued_plan_id, "total", time.perf_counter() - build_started)
            return True
        finally:
            semaphore.release()


def _build_failure_details(exc: Exception) -> dict:
    """Structured recovery facts for a failed build; empty when the failure has none.

    The polling client receives the persisted code and message after the worker exits, so the
    per-session reasons and suggestions must be stored with the row, not left in the thread.
    """
    if isinstance(exc, schedule_mod.NoSessionAvailable):
        return {
            "reasons": {str(name): str(reason) for name, reason in exc.reasons.items()},
            "suggestions": list(schedule_mod.NO_SESSION_SUGGESTIONS),
        }
    return {}


def _build_failure(exc: Exception) -> tuple[str, str]:
    """Map a build failure to an owner-safe code and message (no paths or tracebacks)."""
    if isinstance(exc, schedule_mod.NoSessionAvailable):
        return "no_session_available", str(exc)[:200]
    if isinstance(exc, SessionTargetRequired):
        return "max_session_minutes_required", str(exc)[:200]
    if isinstance(exc, PlanNotExecutable):
        return "constraint_veto", (
            "a recorded constraint forbids this session: " + str(exc)
        )[:200]
    try:
        from strength_coach.prescribe.resolver import ResolverBuildError

        if isinstance(exc, ResolverBuildError):
            stage = getattr(exc, "stage", None)
            detail = str(exc) or "resolver build failed"
            return "resolver_build_failed", (f"{stage}: {detail}" if stage else detail)
    except Exception:  # pragma: no cover - import guard only
        pass
    return "build_failed", str(exc)[:200] or "prescription build failed"


class _Dispatcher:
    """One dispatcher thread bound to one database, with its own wake and stop events.

    The events are per instance, not module globals. A single process can serve more than one
    database — every test does, through its own temporary file — and a retired thread that is
    still finishing a build must not consume the wake meant for its successor, nor be revived
    when a shared stop flag is cleared. Both are how a queued request stayed unbuilt for the
    whole client wait while an idle thread watched a database nobody was using.
    """

    def __init__(self, db_path, slot: threading.Semaphore) -> None:
        self.db_path = db_path
        self.slot = slot
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.thread = threading.Thread(
            target=self._loop, name=DISPATCHER_NAME, daemon=True,
        )

    def _loop(self) -> None:
        while not self.stop.is_set():
            try:
                worked = drain_once(self.db_path, self.slot)
            except Exception:  # a dispatcher that dies strands the queue
                LOGGER.exception("iOS plan dispatcher iteration failed")
                worked = False
                time.sleep(1.0)
            if not worked:
                self.wake.wait(timeout=IDLE_WAIT_SECONDS)
                self.wake.clear()

    def is_alive(self) -> bool:
        return self.thread.is_alive()

    def start(self) -> None:
        self.thread.start()

    def signal_stop(self) -> None:
        self.stop.set()
        self.wake.set()

    def join(self, timeout: float) -> None:
        self.thread.join(timeout=timeout)


def _same_database(left, right) -> bool:
    return os.path.realpath(os.fspath(left)) == os.path.realpath(os.fspath(right))


def start_dispatcher(db_path=None, slot: threading.Semaphore | None = None) -> None:
    """Start the dispatcher for this database, replacing one watching a different file.

    Safe to call on every request: the running dispatcher for the same database is woken, not
    duplicated, and a live dispatcher for another database is retired first. A dispatcher that
    dies is replaced.
    """
    global _dispatcher
    target = db_path if db_path is not None else db.default_db_path()
    semaphore = slot if slot is not None else threading.Semaphore(1)
    with _dispatcher_lock:
        current = _dispatcher
        if current is not None and current.is_alive() and _same_database(current.db_path, target):
            current.wake.set()
            return
        if current is not None:
            current.signal_stop()
        _dispatcher = None
    if current is not None:
        # Outside the lock: the thread never takes it, but a slow build must not stall a request.
        current.join(timeout=IDLE_WAIT_SECONDS + 1.0)
    with _dispatcher_lock:
        if _dispatcher is not None and _dispatcher.is_alive():
            _dispatcher.wake.set()
            return
        dispatcher = _Dispatcher(target, semaphore)
        _dispatcher = dispatcher
        dispatcher.start()


def dispatcher_running() -> bool:
    dispatcher = _dispatcher
    return dispatcher is not None and dispatcher.is_alive()


def stop_dispatcher() -> None:
    """Test helper: stop the singleton so a later start does not inherit its database."""
    global _dispatcher
    with _dispatcher_lock:
        dispatcher = _dispatcher
        _dispatcher = None
    if dispatcher is not None:
        dispatcher.signal_stop()
        dispatcher.join(timeout=IDLE_WAIT_SECONDS + 1.0)

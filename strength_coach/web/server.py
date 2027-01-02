"""A local-only HTTP UI over the same Python core the CLI uses.

Design constraints, deliberately:

* bind to 127.0.0.1 by default and refuse to pretend there is authentication;
* every number still comes from the deterministic core — the UI only serialises it;
* the CLI remains the automation surface; this is an additional front end;
* no external assets, so the page works offline.
"""

from __future__ import annotations

import copy
import dataclasses
import datetime
import hashlib
import json
import logging
import math
import mimetypes
import sqlite3
import sys
import threading
import time
import uuid
import webbrowser
from collections import deque
from collections.abc import Mapping
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, unquote, urlparse

import pandas as pd

from strength_coach import (
    __version__,
    adherence,
    core_config,
    history,
    ios_config,
    modalities,
    plan_validity,
    reconciliation,
    settings_profile,
    settings_registry,
    workout,
    workout_execution,
)
from strength_coach.agents.client import LLMError
from strength_coach.agents.config import (
    PROVIDERS,
    LLMConfigError,
    build_client,
    config_path,
    describe,
    load_settings,
    update_llm_settings,
)
from strength_coach.analytics import core as derived_core
from strength_coach.analytics import status_snapshot as analytics_status_snapshot
from strength_coach.critique import UnknownSessionError, build_facts
from strength_coach.domain import athlete_state
from strength_coach.domain import rir as rir_mod
from strength_coach.domain.symptom_vocabulary import SymptomVocabulary
from strength_coach.features import (
    adherence_analytics,
    cardio_metrics,
    config_inventory,
    continuity_calibration,
    heavy_spinal,
    hr_recovery,
    injury_signal,
    monitoring,
    rep_velocity,
    retrospective_validation,
    vbt_calibration,
)
from strength_coach.features import breaks as breaks_feature
from strength_coach.features import coaching as coaching_feature
from strength_coach.features import deload as deload_feature
from strength_coach.features import demands as demands_feature
from strength_coach.features import derived as derived_feature
from strength_coach.features import e1rm_override_ledger as e1rm_override_ledger_feature
from strength_coach.features import exercise_history as exercise_history_feature
from strength_coach.features import exposure as exposure_ratio_feature
from strength_coach.features import fatigue_fitness as fatigue_fitness_feature
from strength_coach.features import form_assessment as form_assessment_feature
from strength_coach.features import illness as illness_feature
from strength_coach.features import measurements as measurements_feature
from strength_coach.features import monitoring_analysis as monitoring_analysis_feature
from strength_coach.features import nudges as nudges_feature
from strength_coach.features import observations as observations_feature
from strength_coach.features import outcomes as outcomes_feature
from strength_coach.features import programme as programme_feature
from strength_coach.features import progress as progress_feature
from strength_coach.features import prospective as prospective_feature
from strength_coach.features import recovery_guard as recovery_guard_feature
from strength_coach.features import regime_change as regime_feature
from strength_coach.features import relative_strength as relative_strength_feature
from strength_coach.features import residual as residual_feature
from strength_coach.features import reviews as reviews_feature
from strength_coach.features import rir_distribution as rir_distribution_feature
from strength_coach.features import shadow_report as shadow_report_feature
from strength_coach.features import strength_trend as strength_trend_feature
from strength_coach.features import vbt_performance as vbt_performance_feature
from strength_coach.features import vbt_profile as vbt_profile_feature
from strength_coach.features import volume as volume_feature
from strength_coach.features import weekly as weekly_feature
from strength_coach.intelligence import api as intelligence_api
from strength_coach.prescribe import (
    build_prescription,
    fatigue_selection,
    pattern_admin,
    resolver,
    resolver_admin,
    resolver_policy,
    rust_deload,
    session_choice,
    session_identity,
    templates,
    volume_settings,
)
from strength_coach.prescribe import constraints as start_guard
from strength_coach.prescribe import deload as deload_mod
from strength_coach.prescribe import minimum_session as minimum_session_mod
from strength_coach.prescribe import persistence as prescription_persistence
from strength_coach.prescribe import schedule as schedule_mod
from strength_coach.prescribe import selection as selection_mod
from strength_coach.prescribe import summary as programme_summary
from strength_coach.prescribe import time_fit as time_fit_mod
from strength_coach.prescribe import volume_budget as volume_budget_mod
from strength_coach.prescribe.config import Thresholds
from strength_coach.prescribe.evaluator import EvaluationInputs
from strength_coach.prescribe.models import plan_item_payload
from strength_coach.rules import RuleContext
from strength_coach.scheduling import JOB_CARDIO_LINK, trigger
from strength_coach.store import (
    cardio,
    db,
    exercise_add,
    exercise_admin,
    exercise_notes,
    importer,
    ios_devices,
    ios_workflow,
    queries,
    repositories,
    server_identity,
    symptom_attribution,
)
from strength_coach.utils import config_write, docs_manifest, exercises, io_utils, paths
from strength_coach.web import (
    database_transfer,
    exercise_reference,
    ios_plan_worker,
    markdown,
    plan_amendments,
    plan_requests,
    scheduler_admin,
    validation,
)
from strength_coach.web import options as options_mod
from strength_coach.web import reference_bundle as reference_bundle_service

ROOT = Path(__file__).resolve().parents[2]
STATIC = Path(__file__).resolve().parent / "static"

# Two 20 MiB CSVs plus JSON escaping and keys; see docs/technical/features/WEB-UI.md. The per-file limit
# remains in _import; this is the HTTP-boundary guard.
MAX_BODY_BYTES = 64 * 1024 * 1024
MAX_IMPORT_FILE_BYTES = 20 * 1024 * 1024

# Phase 2 adds readiness_write and activates the write capabilities. The map is explicit so the
# phone can distinguish "not built" from "temporarily unavailable"; the config flag can turn the
# write capabilities off while leaving the read facade available.
IOS_API_VERSION = "1"
IOS_BASE_CAPABILITIES = {
    "prescription": False,
    "workout_write": False,
    "healthkit": False,
    "healthkit_readiness": False,
    "healthkit_activity": False,
    "offline": False,
    "manual_recovery": False,
}
IOS_HISTORY_DEFAULT_LIMIT = 50
IOS_HISTORY_MAX_LIMIT = 100
IOS_PROGRESS_DEFAULT_WEEKS = 8
IOS_PROGRESS_MAX_WEEKS = 52

LOGGER = logging.getLogger(__name__)
_LOG_BUFFER: deque[dict[str, Any]] = deque(maxlen=500)
_LOG_LOCK = threading.Lock()


class _BufferLogHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        with _LOG_LOCK:
            _LOG_BUFFER.append({
                "time": datetime.datetime.fromtimestamp(record.created).isoformat(timespec="seconds"),
                "level": record.levelname,
                "logger": record.name,
                "message": message,
            })


if not any(isinstance(handler, _BufferLogHandler) for handler in logging.getLogger().handlers):
    _log_handler = _BufferLogHandler()
    _log_handler.setLevel(logging.INFO)
    logging.getLogger().addHandler(_log_handler)

# Tracebacks must reach stderr/journald, not only the in-memory UI buffer: without a stream
# handler a POST 500 is undiagnosable after restart. Root level INFO so LOGGER.info is not
# filtered before it reaches either handler. Guarded against duplicate handlers on reimport.
if not any(
    getattr(handler, "_strength_coach_stream", False)
    for handler in logging.getLogger().handlers
):
    _stream_handler = logging.StreamHandler(sys.stderr)
    cast(Any, _stream_handler)._strength_coach_stream = True
    _stream_handler.setLevel(logging.INFO)
    _stream_handler.setFormatter(
        logging.Formatter("%(levelname)s %(name)s: %(message)s")
    )
    logging.getLogger().addHandler(_stream_handler)
logging.getLogger().setLevel(logging.INFO)


class RequestError(Exception):
    """A client error raised before the route; close the socket for framing faults."""

    def __init__(
        self, status: int, message: str, *, close: bool = False, code: str | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.close = close
        self.code = code


class FieldError(ValueError):
    """A validation failure that names the form fields responsible."""

    def __init__(self, message: str, fields: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.fields = dict(fields or {})


TEMPLATE_BACKUPS = ROOT / "data" / "template-backups"
TEMPLATE_BACKUP_KEEP = 20


def _backup_template(path) -> None:
    TEMPLATE_BACKUPS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    (TEMPLATE_BACKUPS / f"session-types-{stamp}.yaml").write_bytes(path.read_bytes())
    backups = sorted(TEMPLATE_BACKUPS.glob("session-types-*.yaml"))
    for old in backups[:-TEMPLATE_BACKUP_KEEP]:
        old.unlink(missing_ok=True)


def _write_template(text: str) -> None:
    """Back up and replace the session templates under the config-write lock.

    The backup read and the replace are one unit, and the generated-doc worker (which
    reads the templates) cannot run between them or over a concurrent template save.
    """
    with config_write.CONFIG_WRITE_LOCK:
        path = paths.session_types_yaml()
        if path.exists():
            _backup_template(path)
        config_write.atomic_write_text(path, text)


_GENERATED_DOC_COND = threading.Condition()
_GENERATED_DOC_STATE: dict[str, Any] = {
    "pending": False, "running": False, "worker": None,
}
_GENERATED_DOC_DEBOUNCE_SECONDS = 0.5


def _generated_docs_refreshing() -> bool:
    """Whether a queued or running generated-document refresh is still pending."""
    with _GENERATED_DOC_COND:
        return bool(
            _GENERATED_DOC_STATE["pending"] or _GENERATED_DOC_STATE["running"]
        )


def _refresh_generated_docs() -> None:
    """Regenerate the mechanical docs that the removable UI config files feed.

    Runs on the shared worker, never on the save thread. The engine example is the slow part
    (several seconds), so a failed refresh is logged and leaves the docs stale for the next
    UI save rather than making a successful config save fail.

    The whole refresh holds the config-write lock: the generators read the taxonomy,
    catalogue source and templates, so an exercise or template save must not land
    half-way through and leave the generated files describing a mix of two states.
    Each generator also takes the (re-entrant) lock itself for direct callers.
    """
    with config_write.CONFIG_WRITE_LOCK:
        try:
            if str(ROOT) not in sys.path:
                sys.path.insert(0, str(ROOT))
            from tools import build_catalogue as catalogue_tool
            from tools import programme_summary as summary_tool
            from tools import workout_generation_example as example_tool
        except Exception:
            LOGGER.exception("generated documentation tools are unavailable")
            return
        for label, refresh in (
            ("catalogue", catalogue_tool.write),
            ("programme summary", summary_tool.write),
            ("workout example", example_tool.write),
        ):
            try:
                refresh()
            except Exception:
                LOGGER.exception("%s documentation refresh failed", label)


def _generated_doc_worker() -> None:
    """One coalescing worker: many UI saves become one refresh, then one more if needed."""
    while True:
        with _GENERATED_DOC_COND:
            while not _GENERATED_DOC_STATE["pending"]:
                _GENERATED_DOC_COND.wait()
            # Coalesce a burst of UI saves before reading the files the generators use.
            _GENERATED_DOC_COND.wait(_GENERATED_DOC_DEBOUNCE_SECONDS)
            _GENERATED_DOC_STATE["pending"] = False
            _GENERATED_DOC_STATE["running"] = True
        try:
            _refresh_generated_docs()
        finally:
            with _GENERATED_DOC_COND:
                _GENERATED_DOC_STATE["running"] = False


def _schedule_generated_doc_refresh() -> None:
    """Mark the generated docs dirty and make sure the one worker is running."""
    with _GENERATED_DOC_COND:
        _GENERATED_DOC_STATE["pending"] = True
        worker = _GENERATED_DOC_STATE.get("worker")
        if worker is None or not worker.is_alive():
            worker = threading.Thread(
                target=_generated_doc_worker, name="generated-doc-refresh", daemon=True,
            )
            _GENERATED_DOC_STATE["worker"] = worker
            worker.start()
        _GENERATED_DOC_COND.notify()


def _json_default(value: Any) -> Any:
    if hasattr(value, "__dict__"):
        return value.__dict__
    return str(value)


def _ios_capabilities() -> dict[str, Any]:
    """Phase 2 capabilities; write capabilities follow the iOS mutation switch.

    The capability object is additive: boolean feature flags keep their meaning, and the
    numeric retention/window limits let a client reason about receipts and late work without
    hard-coding server configuration. ``offline`` advertises support for the unified offline
    execution contract (durable capture replay, merge and reconciliation), not server
    reachability, so it follows the same write switch as the other write capabilities.
    """
    config = ios_config.load_config()
    enabled = config.mutations_enabled
    capabilities: dict[str, Any] = dict(IOS_BASE_CAPABILITIES)
    capabilities["prescription"] = enabled
    capabilities["workout_write"] = enabled
    capabilities["healthkit_readiness"] = enabled
    capabilities["healthkit_activity"] = enabled
    capabilities["offline"] = enabled
    capabilities["manual_recovery"] = enabled
    # Additive read route; advertised only because the route exists, per the contract.
    capabilities["intelligence_read"] = True
    capabilities["receipt_retention_days"] = config.receipt_retention_days
    capabilities["reconciliation_window_days"] = config.reconciliation_window_days
    return capabilities


def _parse_iso_utc(value: str) -> datetime.datetime:
    """Parse a stored or client-supplied ISO-8601 timestamp into UTC.

    A naive value is read as UTC rather than rejected: every stored timestamp is written with a
    timezone, and the only naive inputs are older clients that sent local time.
    """
    try:
        parsed = datetime.datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError("timestamp must be ISO-8601") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.UTC)
    return parsed.astimezone(datetime.UTC)


def _elapsed_seconds(start_iso: str, end_iso: str) -> int:
    """Whole seconds between two stored ISO timestamps; never negative, never a guess."""
    try:
        start = datetime.datetime.fromisoformat(str(start_iso))
        end = datetime.datetime.fromisoformat(str(end_iso))
    except ValueError:
        return 0
    if start.tzinfo is None:
        start = start.replace(tzinfo=datetime.UTC)
    if end.tzinfo is None:
        end = end.replace(tzinfo=datetime.UTC)
    return max(0, int((end - start).total_seconds()))


def _ios_clock(now: datetime.datetime | None = None) -> dict[str, Any]:
    """Server-local date/time and offset, never a UTC slice of a local timestamp.

    The phone must not infer the training date from UTC, so both the date and the numeric
    offset are sent. The timezone name is the platform abbreviation (e.g. GMT/BST); Phase 1
    deliberately does not send an IANA name (contract §11.2).
    """
    at = (now or datetime.datetime.now()).astimezone()
    offset = at.utcoffset() or datetime.timedelta(0)
    return {
        "server_date": at.date().isoformat(),
        "server_time": at.isoformat(timespec="seconds"),
        "utc_offset_minutes": int(offset.total_seconds() // 60),
        "server_timezone": at.tzname() or "UTC",
    }


def _ios_query_int(query: dict, name: str, default: int, *,
                   minimum: int, maximum: int | None = None) -> int:
    values = query.get(name)
    if not values:
        return default
    raw = str(values[0]).strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        message = f"{name} must be an integer"
        raise FieldError(message, {name: message}) from None
    if value < minimum or (maximum is not None and value > maximum):
        message = (
            f"{name} must be at least {minimum}" if maximum is None
            else f"{name} must be between {minimum} and {maximum}"
        )
        raise FieldError(message, {name: message})
    return value


def _ios_query_date(query: dict, name: str) -> str | None:
    values = query.get(name)
    if not values:
        return None
    raw = str(values[0]).strip()
    try:
        datetime.date.fromisoformat(raw)
    except ValueError:
        message = f"{name} must be YYYY-MM-DD"
        raise FieldError(message, {name: message}) from None
    return raw


def _ios_history_params(query: dict) -> dict[str, Any]:
    limit = _ios_query_int(
        query, "limit", IOS_HISTORY_DEFAULT_LIMIT,
        minimum=1, maximum=IOS_HISTORY_MAX_LIMIT,
    )
    offset = _ios_query_int(query, "offset", 0, minimum=0)
    start = _ios_query_date(query, "start")
    end = _ios_query_date(query, "end")
    if start and end and start > end:
        message = "start must be on or before end"
        raise FieldError(message, {"start": message})
    return {"limit": limit, "offset": offset, "start": start, "end": end}


def _ios_progress_params(query: dict) -> dict[str, Any]:
    weeks = _ios_query_int(
        query, "weeks", IOS_PROGRESS_DEFAULT_WEEKS,
        minimum=1, maximum=IOS_PROGRESS_MAX_WEEKS,
    )
    return {"weeks": weeks, "date": _ios_query_date(query, "date")}


def _item_dict(item) -> dict:
    return plan_item_payload(item)


def prescription_dict(prescription) -> dict:
    return {
        "for_date": prescription.for_date,
        "session_type": prescription.session_type,
        "session_label": session_identity.label(prescription.session_type),
        "session_kind": (
            "volume_fill" if session_identity.is_volume_fill(prescription.session_type)
            else "technique" if session_identity.is_technique(prescription.session_type)
            else "accessory" if session_identity.is_accessory(prescription.session_type)
            else "normal"
        ),
        "session_original_type": session_identity.original_type(prescription.session_type),
        "counts_as_main": session_identity.counts_as_main(prescription.session_type),
        "fallback_level": prescription.fallback_level,
        "rule_document_version": prescription.rule_document_version,
        "calibration_ids": list(prescription.calibration_ids),
        "executable": prescription.executable,
        "items": [_item_dict(item) for item in prescription.items],
        "warnings": list(prescription.warnings),
        "issues": list(prescription.issues),
        # Frozen top-set outcome: {status, reason_code, reason} plus the applied loads.
        "top_set": prescription.notes.get("top_set"),
        # A plan the resolver had to shorten. `injury_modified` is used only when an active
        # injury link caused an omission; every other empty-pool fallback is `modified_session`.
        # Clients show the matching banner; the omitted slots and their causes are in the note.
        "injury_modified": prescription.notes.get("injury_modified"),
        "modified_session": prescription.notes.get("modified_session"),
        "notes": prescription.notes,
        "template_digest": (prescription.notes.get("resolver") or {}).get("template_digest"),
        "policy_digest": (prescription.notes.get("resolver") or {}).get("policy_digest"),
        "input_hash": (prescription.notes.get("resolver") or {}).get("input_hash"),
        "generated_session": (prescription.notes.get("resolver") or {}).get(
            "generated_session"
        ),
    }


def _session_rows(conn, limit: int = 20) -> list[dict]:
    rows = conn.execute(
        """
        SELECT s.session_id, s.occurred_on, s.session_type, s.set_count, s.working_set_count,
               s.main_lifts, s.tonnage_kg, s.needs_review, s.edited_at
          FROM session s
         WHERE s.voided = 0
         ORDER BY s.occurred_on DESC
         LIMIT ?
        """,
        (int(limit),),
    ).fetchall()
    out = []
    for row in rows:
        data = dict(row)
        try:
            data["main_lifts"] = json.loads(data.get("main_lifts") or "[]")
        except (TypeError, ValueError):
            data["main_lifts"] = []
        out.append(data)
    return out


def _merge_live(live: list, targets: list[dict]) -> list[dict]:
    """Put client-collected surfaces (headings rendered by script) ahead of the indexed results."""
    merged: list[dict] = []
    seen: set[str] = set()
    for item in live[:8]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        view = str(item.get("view") or "").strip()
        target = str(item.get("target") or "").strip()
        if not (title and view and target) or target in seen:
            continue
        seen.add(target)
        merged.append({
            "kind": "panel",
            "score": 1.0,
            "title": title[:120],
            "subtitle": str(item.get("subtitle") or "").strip()[:80],
            "view": view[:40],
            "target": target[:120],
            "doc": "",
            "anchor": "",
        })
    for row in targets:
        key = str(row.get("target") or "")
        if key and key in seen:
            continue
        seen.add(key)
        merged.append(row)
    return merged[:10]


def _docs() -> list[dict]:
    labels = docs_manifest.manifest().category_labels
    return [
        {
            "name": doc.path,
            "title": doc.title,
            "description": doc.description,
            "category": doc.category,
            "category_label": labels[doc.category],
            "status": doc.status,
        }
        for doc in docs_manifest.public_docs()
    ]


def _number(value):
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise ValueError("number expected")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("number must be finite")
    return number


def _integer(value):
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise ValueError("integer value expected")
    number = float(value)
    if not math.isfinite(number) or number != int(number):
        raise ValueError("integer value expected")
    return int(number)


def _correction_values(body: dict, *, velocity_key: str) -> dict:
    """Only the correction fields actually present in the body.

    An omitted field must keep its current value; an explicit null clears a nullable
    measurement. Passing every field unconditionally turned omission into null.
    """
    values: dict = {}
    if "exercise_id" in body:
        values["exercise_id"] = body.get("exercise_id")
    if "load_kg" in body:
        values["load_kg"] = _number(body.get("load_kg"))
    if "reps" in body:
        values["reps"] = _integer(body.get("reps"))
    if "rir" in body:
        values["rir"] = _integer(body.get("rir"))
    if velocity_key in body:
        values["velocity"] = _number(body.get(velocity_key))
    return values


def _validate_template_text(text: str) -> dict:
    """Validate edited session templates against collections/taxonomy/patterns."""
    from strength_coach.utils import config_io

    catalogue, _source = config_io.load_yaml("catalogue")
    patterns, _patterns_source = config_io.load_yaml("patterns")
    return templates.validate_text(
        text,
        collections_document=catalogue or {},
        entities=exercises.taxonomy().entities,
        patterns_document=patterns or {},
    )


def _exercise_fields(message: str) -> dict[str, str]:
    """Map the exercise writer's messages to the editor's form fields."""
    text = message.lower()
    if "id must" in text:
        field = "id"
    elif "display" in text:
        field = "display"
    elif "log name" in text:
        field = "log_names"
    elif "pattern" in text:
        field = "pattern"
    elif "primary_muscles" in text:
        field = "primary_muscles"
    elif "vbt_family" in text:
        field = "vbt_family"
    elif "spinal_cost" in text:
        field = "spinal_cost"
    elif any(token in text for token in (
        "catalogue", "tax", "collection", "load_basis", "inference",
    )):
        field = "catalogue"
    elif "note" in text:
        field = "note"
    else:
        field = "props"
    return {field: message}


def _manual_set_values(body: dict) -> tuple[int, int | None, float | None, float | None]:
    """Validate one manually entered set; imports keep their own legacy path."""
    try:
        reps = _integer(body.get("reps"))
    except (TypeError, ValueError) as exc:
        raise FieldError("reps must be an integer", {"reps": "must be an integer"}) from exc
    try:
        rir = _integer(body.get("rir"))
    except (TypeError, ValueError) as exc:
        raise FieldError("RIR must be an integer", {"rir": "must be an integer"}) from exc
    try:
        load = _number(body.get("load_kg"))
    except (TypeError, ValueError) as exc:
        raise FieldError("load must be a number", {"load_kg": "must be a number"}) from exc
    try:
        velocity = _number(body.get("velocity"))
    except (TypeError, ValueError) as exc:
        raise FieldError("velocity must be a number", {"velocity": "must be a number"}) from exc
    if reps is None:
        raise FieldError("reps are required", {"reps": "required"})
    if reps < 0:
        raise FieldError("reps cannot be negative", {"reps": "must be non-negative"})
    if rir is not None and not 0 <= rir <= 6:
        raise FieldError("RIR must be 0-6", {"rir": "must be 0-6"})
    if load is not None and load < 0:
        raise FieldError("load cannot be negative", {"load_kg": "must be non-negative"})
    if velocity is not None and velocity < 0:
        raise FieldError("velocity cannot be negative", {"velocity": "must be non-negative"})
    return reps, rir, load, velocity


def _field_call(fn, field: str, *args, **kwargs):
    """Run one validator and turn its message into a field-scoped 400."""
    try:
        return fn(*args, **kwargs)
    except ValueError as exc:
        raise FieldError(str(exc), {field: str(exc)}) from exc


def _list(value, default=None) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return list(default or [])


def _int_or_none(value):
    return None if value in (None, "") else int(value)


def _parse_date(value: str) -> str:
    """Validate a YYYY-MM-DD date and return it unchanged."""
    return datetime.date.fromisoformat(str(value)).isoformat()


def _truth(value) -> bool:
    if isinstance(value, str):
        return value.lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _web_minimum_target(value, *, minimum_session: bool) -> int | None:
    """Validate the MOD-MIN-001 target from the web form at the request boundary.

    The builder accepts only the configured targets (30/45/60 by default). Reject anything
    else here with a field error instead of accepting the request and failing later.
    """
    if not minimum_session or value in (None, ""):
        return None
    allowed = minimum_session_mod.allowed_targets()
    message = f"must be one of {minimum_session_mod.targets_text()}"
    if isinstance(value, (bool, float)) or not isinstance(value, (int, str)):
        raise FieldError("target_minutes " + message, {"target_minutes": message})
    try:
        target = int(value)
    except (TypeError, ValueError) as exc:
        raise FieldError("target_minutes " + message, {"target_minutes": message}) from exc
    if target not in allowed:
        raise FieldError("target_minutes " + message, {"target_minutes": message})
    return target


_PROGRAMME_JOBS: dict[str, dict[str, Any]] = {}
_PROGRAMME_JOBS_LOCK = threading.Lock()
# Resolver preview, Workflow prescription and programme forecasts are all CPU-bound. One
# shared slot prevents two multi-minute builds from competing on the four ODROID cores.
_CPU_JOB_SLOTS = threading.Semaphore(1)
_READ_CACHE: dict[tuple, dict] = {}
_READ_CACHE_LOCK = threading.Lock()
_READ_CACHE_MAX = 16


def _db_stamp(path: str | Path) -> tuple[int, int]:
    stat = Path(path).stat()
    return stat.st_mtime_ns, stat.st_size


def _cache_get(key: tuple) -> dict | None:
    with _READ_CACHE_LOCK:
        return _READ_CACHE.get(key)


def _cache_set(key: tuple, value: dict) -> None:
    with _READ_CACHE_LOCK:
        _READ_CACHE[key] = value
        while len(_READ_CACHE) > _READ_CACHE_MAX:
            _READ_CACHE.pop(next(iter(_READ_CACHE)))
_PROGRAMME_JOB_TTL_SECONDS = 3600
_PROGRAMME_JOB_MAX = 20


MAX_PROGRAMME_WEEKS = 26


def _programme_request(body: dict) -> dict[str, Any]:
    # The UI already bounds the horizon; the API must too, or a huge forecast is a local DoS
    # (DEC-PROGRAMME-09).
    weeks = int(body.get("weeks") or 4)
    if not 1 <= weeks <= MAX_PROGRAMME_WEEKS:
        raise ValueError(
            f"weeks must be between 1 and {MAX_PROGRAMME_WEEKS}, got {weeks}"
        )
    return {
        "start": datetime.date.today().isoformat() if _truth(body.get("remaining"))
        else (body.get("start") or None),
        "weeks": weeks,
        "sessions_per_week": int(body.get("sessions_per_week") or 3),
        "start_session_type": body.get("start_session_type") or None,
        "apply_selection": _truth(body.get("apply_selection")),
        "selection_confirmed": _truth(body.get("selection_confirmed")),
    }


def programme_payload(conn, body: dict) -> dict:
    request = _programme_request(body)
    pages = programme_feature.build_programme(
        conn,
        start=request["start"],
        weeks=request["weeks"],
        per_week=request["sessions_per_week"],
        start_session_type=request["start_session_type"],
        apply_deload=True,
        apply_selection=request["apply_selection"],
        selection_confirmed=request["selection_confirmed"],
    )
    return {"entries": [
        {"date": entry.on_date,
         "session_type": entry.session_type,
         "deload_reason": entry.deload_reason,
         "deload_suggestion": entry.deload_suggestion,
         "deload_applied": entry.deload_applied,
         "prescription": prescription_dict(entry.prescription)}
        for entry in pages
    ]}


def _programme_block_week(
    conn, on_date: str
) -> tuple[int | None, Mapping[str, Any] | None]:
    """Read the trained block week, core-derived flag-on (issue #145).

    Flag-on also returns the narrow core context so the caller can reuse it for
    the programme header and injury signal instead of spawning the CLI again;
    flag-off returns the RuleContext-derived week and no core context.
    """
    from strength_coach.prescribe.resolver_settings import ResolverSettings

    if ResolverSettings.load(conn, on_date).rust_enabled:
        from strength_coach.prescribe import rust_context

        core_context = rust_context.read_only_context(conn, on_date)
        week = core_context.get("block_week")
        return (
            week if isinstance(week, int) and not isinstance(week, bool) else None
        ), core_context
    return RuleContext.from_store(conn, end=on_date).block_week_index, None


def _database_revision(conn) -> list[list[str | int]]:
    """Cheap fingerprint of the live database files for the programme cache.

    Hashing every history row would make the key as expensive as the build. SQLite writes
    update the database or WAL file metadata, so size/mtime is enough to stop a cached
    forecast surviving newly imported sessions, readiness or profile state. The `-shm` file
    is deliberately excluded: it changes on ordinary reads and would defeat the cache.
    """
    row = conn.execute("PRAGMA database_list").fetchone()
    path = str(row[2]) if row and row[2] else ""
    if not path:
        return []
    revision: list[list[str | int]] = []
    for suffix in ("", "-wal"):
        candidate = Path(path + suffix)
        try:
            stat = candidate.stat()
        except FileNotFoundError:
            continue
        revision.append([suffix, stat.st_size, stat.st_mtime_ns])
    return revision


def _config_digest() -> str:
    """Digest of every configuration document the forecast build reads.

    This replaces a hand-maintained list of four paths. The build reads many documents, so the
    list was missing most of them: editing a load-bound document such as the thresholds did
    not invalidate the forecast. Hashing the bundle the build itself
    gathers means the key cannot drift from what the build reads, and the gathering-completeness
    test in `tests/test_prescribe_core.py` keeps the bundle honest.

    Parsing is memoised per file stamp by `yaml_files`, so repeated calls in one process re-read
    only what changed. This is the same cost class as the four file reads it replaces.
    """
    from strength_coach.prescribe.canonical import canonical_json
    from strength_coach.prescribe.gather import load_config_bundle

    return hashlib.sha256(
        canonical_json(load_config_bundle(), path="config").encode("utf-8")
    ).hexdigest()


def programme_cache_key(conn, body: dict) -> str:
    request = _programme_request(body)
    day = request["start"] or datetime.date.today().isoformat()
    state = settings_profile.state(conn, day)
    state.pop("history", None)
    material = {
        "version": __version__,
        "request": request,
        "database_revision": _database_revision(conn),
        "profile": state,
        "config": _config_digest(),
    }
    return hashlib.sha256(
        json.dumps(material, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def _programme_job_cleanup() -> None:
    cutoff = datetime.datetime.now().timestamp() - _PROGRAMME_JOB_TTL_SECONDS
    stale = [
        job_id for job_id, job in _PROGRAMME_JOBS.items()
        if job["created_at"] < cutoff
    ]
    for job_id in stale:
        _PROGRAMME_JOBS.pop(job_id, None)
    while len(_PROGRAMME_JOBS) > _PROGRAMME_JOB_MAX:
        oldest = min(_PROGRAMME_JOBS, key=lambda key: _PROGRAMME_JOBS[key]["created_at"])
        _PROGRAMME_JOBS.pop(oldest, None)


def _run_programme_job(job_id: str, db_path, body: dict) -> None:
    try:
        with db.Store(db_path) as store:
            result = programme_payload(store.connection, body)
        with _PROGRAMME_JOBS_LOCK:
            if job_id in _PROGRAMME_JOBS:
                _PROGRAMME_JOBS[job_id].update(status="done", result=result)
    except Exception as exc:  # expected validation failures are returned to the poller
        with _PROGRAMME_JOBS_LOCK:
            if job_id in _PROGRAMME_JOBS:
                _PROGRAMME_JOBS[job_id].update(status="error", error=str(exc))
    finally:
        _CPU_JOB_SLOTS.release()


MAX_RUNNING_PROGRAMME_JOBS = 1


def start_programme_job(db_path, body: dict) -> dict:
    _programme_request(body)  # validate the horizon before spending a thread
    with _PROGRAMME_JOBS_LOCK:
        _programme_job_cleanup()
        running = sum(
            1 for job in _PROGRAMME_JOBS.values() if job["status"] == "running"
        )
        if running >= MAX_RUNNING_PROGRAMME_JOBS:
            # A forecast is CPU-bound and reads the same database; queueing duplicates only
            # makes both slower (DEC-PROGRAMME-09).
            raise RequestError(409, "a programme forecast is already running")
        if not _CPU_JOB_SLOTS.acquire(blocking=False):
            raise RequestError(409, "a CPU-heavy job is already running")
        job_id = uuid.uuid4().hex
        job = {
            "job_id": job_id,
            "status": "running",
            "created_at": datetime.datetime.now().timestamp(),
            "result": None,
            "error": None,
        }
        _PROGRAMME_JOBS[job_id] = job
    try:
        threading.Thread(
            target=_run_programme_job, args=(job_id, db_path, body), daemon=True,
        ).start()
    except Exception:
        with _PROGRAMME_JOBS_LOCK:
            _PROGRAMME_JOBS.pop(job_id, None)
        _CPU_JOB_SLOTS.release()
        raise
    return job


def programme_job(job_id: str) -> dict:
    with _PROGRAMME_JOBS_LOCK:
        _programme_job_cleanup()
        job = _PROGRAMME_JOBS.get(job_id)
        if job is None:
            raise KeyError("programme job not found")
        return dict(job)


_RESOLVER_PREVIEW_JOBS: dict[str, dict[str, Any]] = {}
_RESOLVER_PREVIEW_JOBS_LOCK = threading.Lock()
_RESOLVER_PREVIEW_JOB_TTL_SECONDS = 3600
_RESOLVER_PREVIEW_JOB_MAX = 20
MAX_RUNNING_RESOLVER_PREVIEW_JOBS = 1


def _elapsed_ms(started: float) -> int:
    return max(0, round((time.perf_counter() - started) * 1000))


def _resolver_preview_job_cleanup() -> None:
    cutoff = datetime.datetime.now().timestamp() - _RESOLVER_PREVIEW_JOB_TTL_SECONDS
    stale = [
        job_id for job_id, job in _RESOLVER_PREVIEW_JOBS.items()
        if job["created_at"] < cutoff
    ]
    for job_id in stale:
        _RESOLVER_PREVIEW_JOBS.pop(job_id, None)
    while len(_RESOLVER_PREVIEW_JOBS) > _RESOLVER_PREVIEW_JOB_MAX:
        oldest = min(_RESOLVER_PREVIEW_JOBS, key=lambda key: _RESOLVER_PREVIEW_JOBS[key]["created_at"])
        _RESOLVER_PREVIEW_JOBS.pop(oldest, None)


def _run_resolver_preview_job(job_id: str, db_path, body: dict) -> None:
    try:
        with db.Store(db_path) as store:
            # The synchronous endpoint is intentionally kept for API/tests. The preview
            # implementation has no handler state, so the same method can serve the job.
            result = Handler._resolver_preview(store.connection, body)
        with _RESOLVER_PREVIEW_JOBS_LOCK:
            if job_id in _RESOLVER_PREVIEW_JOBS:
                _RESOLVER_PREVIEW_JOBS[job_id].update(status="done", result=result)
    except Exception as exc:
        extra = (
            {"code": "no_session_available", "reasons": exc.reasons}
            if isinstance(exc, schedule_mod.NoSessionAvailable) else {}
        )
        with _RESOLVER_PREVIEW_JOBS_LOCK:
            if job_id in _RESOLVER_PREVIEW_JOBS:
                _RESOLVER_PREVIEW_JOBS[job_id].update(
                    status="error", error=str(exc), **extra
                )
    finally:
        _CPU_JOB_SLOTS.release()


def start_resolver_preview_job(db_path, body: dict) -> dict:
    """Run a slow resolver preview off the request thread; the browser polls a short GET."""
    with _RESOLVER_PREVIEW_JOBS_LOCK:
        _resolver_preview_job_cleanup()
        running = sum(
            1 for job in _RESOLVER_PREVIEW_JOBS.values() if job["status"] == "running"
        )
        if running >= MAX_RUNNING_RESOLVER_PREVIEW_JOBS:
            raise RequestError(409, "a resolver preview is already running")
        if not _CPU_JOB_SLOTS.acquire(blocking=False):
            raise RequestError(409, "a CPU-heavy job is already running")
        job_id = uuid.uuid4().hex
        job = {
            "job_id": job_id,
            "status": "running",
            "created_at": datetime.datetime.now().timestamp(),
            "result": None,
            "error": None,
        }
        _RESOLVER_PREVIEW_JOBS[job_id] = job
    try:
        threading.Thread(
            target=_run_resolver_preview_job, args=(job_id, db_path, body), daemon=True,
        ).start()
    except Exception:
        with _RESOLVER_PREVIEW_JOBS_LOCK:
            _RESOLVER_PREVIEW_JOBS.pop(job_id, None)
        _CPU_JOB_SLOTS.release()
        raise
    return job


def resolver_preview_job(job_id: str) -> dict:
    with _RESOLVER_PREVIEW_JOBS_LOCK:
        _resolver_preview_job_cleanup()
        job = _RESOLVER_PREVIEW_JOBS.get(job_id)
        if job is None:
            raise KeyError("resolver preview job not found")
        return dict(job)


_PRESCRIBE_JOBS: dict[str, dict[str, Any]] = {}
_PRESCRIBE_JOBS_LOCK = threading.Lock()
_PRESCRIBE_JOB_TTL_SECONDS = 3600
_PRESCRIBE_JOB_MAX = 20
MAX_RUNNING_PRESCRIBE_JOBS = 1


def _prescribe_job_cleanup() -> None:
    cutoff = datetime.datetime.now().timestamp() - _PRESCRIBE_JOB_TTL_SECONDS
    stale = [
        job_id for job_id, job in _PRESCRIBE_JOBS.items()
        if job["created_at"] < cutoff
    ]
    for job_id in stale:
        _PRESCRIBE_JOBS.pop(job_id, None)
    while len(_PRESCRIBE_JOBS) > _PRESCRIBE_JOB_MAX:
        oldest = min(_PRESCRIBE_JOBS, key=lambda key: _PRESCRIBE_JOBS[key]["created_at"])
        _PRESCRIBE_JOBS.pop(oldest, None)


def _web_scheduled_decision(
    scheduled, decision_request, issuance_id: str,
) -> tuple[str | None, tuple[str, dict] | None]:
    """Validate the web form's scheduled-deload decision for this build.

    Returns the owner decision the build must apply and, when the athlete answered, the
    write to record after a successful build. The event identity is checked against the
    current event so a stale form cannot decide a different deload.
    """
    pending_decision_write = None
    if decision_request is not None and not isinstance(decision_request, dict):
        raise FieldError(
            "scheduled_deload_decision must be an object",
            {"scheduled_deload_decision": "must be an object"},
        )
    if decision_request is not None:
        required = {
            "event_id", "decision", "expected_decision_id", "operation_id",
        }
        unknown = set(decision_request) - required
        missing = required - set(decision_request)
        if unknown or missing:
            details = {
                key: "not accepted" for key in sorted(unknown)
            }
            details.update({key: "required" for key in sorted(missing)})
            raise FieldError(
                "invalid scheduled-deload decision fields",
                details,
            )
        if scheduled is None or decision_request["event_id"] != scheduled.event_id:
            raise FieldError(
                "scheduled deload event changed; refresh and try again",
                {"event_id": "does not match the current scheduled event"},
            )
        expected_id = decision_request["expected_decision_id"]
        if expected_id is not None and (
            isinstance(expected_id, bool) or not isinstance(expected_id, int)
        ):
            raise FieldError(
                "expected_decision_id must be an integer or null",
                {"expected_decision_id": "must be an integer or null"},
            )
        if not isinstance(decision_request["decision"], str) \
                or decision_request["decision"] not in {
                    "accept", "defer", "dismiss",
                }:
            raise FieldError(
                "decision must be accept, defer, or dismiss",
                {"decision": "must be accept, defer, or dismiss"},
            )
        pending_decision_write = (issuance_id, decision_request)
        owner_decision = {
            "accept": "accepted",
            "defer": "deferred",
            "dismiss": "dismissed",
        }.get(decision_request["decision"])
    else:
        owner_decision = (
            scheduled.owner_decision if scheduled is not None else None
        )
    return owner_decision, pending_decision_write

def _run_prescribe_job(job_id: str, db_path, body: dict) -> None:
    try:
        started = time.perf_counter()
        with db.Store(db_path) as store:
            result = Handler._prescribe(store.connection, body)
        elapsed_ms = _elapsed_ms(started)
        with _PRESCRIBE_JOBS_LOCK:
            if job_id in _PRESCRIBE_JOBS:
                _PRESCRIBE_JOBS[job_id].update(
                    status="done", result=result, build_ms=elapsed_ms
                )
    except Exception as exc:
        extra = (
            {"code": "no_session_available", "reasons": exc.reasons}
            if isinstance(exc, schedule_mod.NoSessionAvailable) else {}
        )
        with _PRESCRIBE_JOBS_LOCK:
            if job_id in _PRESCRIBE_JOBS:
                _PRESCRIBE_JOBS[job_id].update(
                    status="error", error=str(exc), **extra
                )
    finally:
        _CPU_JOB_SLOTS.release()


def start_prescribe_job(db_path, body: dict) -> dict:
    """Run the slow Workflow prescription build off the request thread."""
    with _PRESCRIBE_JOBS_LOCK:
        _prescribe_job_cleanup()
        running = sum(
            1 for job in _PRESCRIBE_JOBS.values() if job["status"] == "running"
        )
        if running >= MAX_RUNNING_PRESCRIBE_JOBS:
            raise RequestError(409, "a prescription build is already running")
        if not _CPU_JOB_SLOTS.acquire(blocking=False):
            raise RequestError(409, "a CPU-heavy job is already running")
        job_id = uuid.uuid4().hex
        job = {
            "job_id": job_id,
            "status": "running",
            "created_at": datetime.datetime.now().timestamp(),
            "result": None,
            "error": None,
            "build_ms": None,
        }
        _PRESCRIBE_JOBS[job_id] = job
    try:
        threading.Thread(
            target=_run_prescribe_job, args=(job_id, db_path, body), daemon=True,
        ).start()
    except Exception:
        with _PRESCRIBE_JOBS_LOCK:
            _PRESCRIBE_JOBS.pop(job_id, None)
        _CPU_JOB_SLOTS.release()
        raise
    return job


def prescribe_job(job_id: str) -> dict:
    with _PRESCRIBE_JOBS_LOCK:
        _prescribe_job_cleanup()
        job = _PRESCRIBE_JOBS.get(job_id)
        if job is None:
            raise KeyError("prescription job not found")
        return dict(job)


def analysis_readonly_connection(db_path: str | Path) -> sqlite3.Connection:
    """Dedicated read-only connection for the monitoring-analysis endpoint."""
    path = Path(db_path)
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


class Handler(BaseHTTPRequestHandler):
    # One assembled reference bundle per (server, database revision, config). The build is
    # the expensive part, so a plan issue must not pay it twice.
    _reference_bundle_cache: dict[tuple, dict] = {}
    _reference_bundle_lock = threading.Lock()

    """HTTP request handler that delegates operations to the shared server services."""

    db_path: str | Path = db.default_db_path()
    service_controller: database_transfer.ServiceController | None = None
    server_version = "strength-coach-web"

    # --- plumbing ---------------------------------------------------------
    def log_message(self, format: str, *args) -> None:
        elapsed = time.monotonic() - getattr(
            self, "_request_started_at", time.monotonic()
        )
        message = f"{self.address_string()} - {format % args} ({elapsed:.2f}s)"
        LOGGER.info(message)
        print(message, flush=True)

    def _send(self, status: int, body: bytes, content_type: str,
              headers: dict[str, str] | None = None) -> None:
        self._response_sent = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        if getattr(self, "close_connection", False):
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: Any,
              headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, default=_json_default).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", headers=headers)

    def _no_session_available(self, exc: Exception) -> None:
        """409 with the per-identity reasons and the explicit fallbacks the client can offer."""
        reasons = dict(getattr(exc, "reasons", {}) or {})
        suggestions = list(schedule_mod.NO_SESSION_SUGGESTIONS)
        self._json(409, {
            "error": str(exc),
            "code": "no_session_available",
            "reasons": reasons,
            "suggestions": suggestions,
            # The iOS error envelope reads details; keep the same facts in both shapes.
            "details": {"reasons": reasons, "suggestions": suggestions},
        })

    def _error(
        self, status: int, message: str, fields: dict[str, str] | None = None,
        code: str | None = None, details: dict[str, Any] | None = None,
    ) -> None:
        # A 4xx is a client contract violation, and the phone cannot show us its request. Logging
        # the message is what makes a rejected sync diagnosable from the server side.
        if status >= 400:
            # Straight to stderr as well as the log: the request line is what an operator greps
            # the journal for, and it must not depend on logger configuration.
            print(
                f"HTTP {status} {urlparse(self.path).path}: {message}",
                file=sys.stderr, flush=True,
            )
        payload: dict[str, Any] = {"error": message}
        if code:
            payload["code"] = code
        if fields:
            payload["fields"] = fields
        if details:
            payload["details"] = details
        self._json(status, payload)

    def _database_controller(self) -> database_transfer.ServiceController:
        """Return the systemd controller, or the test-injected controller."""
        return self.service_controller or database_transfer.SystemdServiceController()

    def _database_transfer_error(self, exc: Exception) -> None:
        """Render a transfer utility or web-service error with its code and details."""
        status, message, code, details = database_transfer.error_response(exc)
        self._error(status, message, code=code, details=details or None)

    def _database_restore_upload(self) -> None:
        """Stream one raw binary restore upload to private staging and preflight it."""
        # A rejected upload can leave unread request bytes, so this endpoint never reuses
        # the connection. The body is streamed to disk; nothing is buffered in memory.
        self.close_connection = True
        if self.headers.get("Transfer-Encoding"):
            raise RequestError(400, "Transfer-Encoding is not supported", close=True)
        values = self.headers.get_all("Content-Length") or []
        if not values:
            raise RequestError(411, "Content-Length is required", close=True)
        if len(values) != 1:
            raise RequestError(400, "multiple Content-Length headers", close=True)
        raw_length = values[0].strip()
        if (not raw_length or len(raw_length) > 20
                or not raw_length.isascii() or not raw_length.isdigit()):
            raise RequestError(400, "invalid Content-Length", close=True)
        media_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if media_type != "application/octet-stream":
            raise RequestError(415, "Content-Type must be application/octet-stream", close=True)
        result = database_transfer.receive_and_preflight_restore(
            self.db_path, self.rfile, int(raw_length),
        )
        self._json(200, result)

    def _serve_download(self, path: Path) -> None:
        """Stream a private export archive as an attachment without exposing its path."""
        try:
            size = path.stat().st_size
        except OSError:
            self._error(404, "export archive not found")
            return
        self._response_sent = True
        self.send_response(200)
        self.send_header("Content-Type", "application/gzip")
        self.send_header("Content-Length", str(size))
        self.send_header(
            "Content-Disposition",
            f'attachment; filename="{path.name}"',
        )
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            with path.open("rb") as handle:
                while True:
                    chunk = handle.read(1024 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            LOGGER.warning("database export download was interrupted")

    @staticmethod
    def _is_database_busy(exc: BaseException) -> bool:
        """True for SQLite lock contention, which is retryable, unlike other faults."""
        if not isinstance(exc, sqlite3.OperationalError):
            return False
        message = str(exc).lower()
        return "locked" in message or "busy" in message

    def _database_busy(self) -> None:
        """503 for lock contention: coded and retryable, so clients back off, not fault."""
        print(
            f"HTTP 503 {urlparse(self.path).path}: database is busy",
            file=sys.stderr, flush=True,
        )
        self._json(503, {
            "error": "database is busy; retry shortly",
            "code": "database_busy",
            "retry_after_ms": 1000,
            "details": {"retry_after_ms": 1000},
        }, headers={"Retry-After": "1"})

    def _unhandled(self, exc: Exception, where: str) -> None:
        """Last-resort handler: busy database is a coded 503, anything else a plain 500."""
        if self._is_database_busy(exc):
            LOGGER.warning("database busy handling %s: %s", where, exc)
            self._database_busy()
            return
        if isinstance(exc, core_config.CoreConfigError):
            # A server fault, never the caller's: the phone must keep its data and try again.
            LOGGER.error("configuration unusable handling %s: %s", where, exc)
            self._error(503, str(exc), code=exc.code)
            return
        LOGGER.exception("unhandled %s", where)
        self._error(500, "internal server error")

    def _body(self) -> dict:
        if self.headers.get("Transfer-Encoding"):
            raise RequestError(400, "Transfer-Encoding is not supported", close=True)
        values = self.headers.get_all("Content-Length") or []
        if not values:
            raise RequestError(411, "Content-Length is required", close=True)
        if len(values) != 1:
            raise RequestError(400, "multiple Content-Length headers", close=True)
        raw_length = values[0].strip()
        if (not raw_length or len(raw_length) > 20
                or not raw_length.isascii() or not raw_length.isdigit()):
            raise RequestError(400, "invalid Content-Length", close=True)
        length = int(raw_length)
        if length > MAX_BODY_BYTES:
            raise RequestError(413, "request body too large", close=True)
        media_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            # A text/plain body is a browser "simple request" that skips the CORS preflight,
            # so accepting it would bypass the origin check instead of complementing it.
            raise RequestError(415, "Content-Type must be application/json", close=True)
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise RequestError(400, "incomplete request body", close=True)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise RequestError(400, "invalid JSON body") from None
        if not isinstance(data, dict):
            raise RequestError(400, "JSON body must be an object")
        return data

    def _with_conn(self, fn):
        store = db.Store(self.db_path)
        try:
            return fn(store.connection)
        finally:
            store.close()

    def _with_analysis_conn(self, fn):
        conn = analysis_readonly_connection(self.db_path)
        try:
            return fn(conn)
        finally:
            conn.close()

    # --- iOS facade -------------------------------------------------------
    def _ios_token(self) -> str | None:
        header = self.headers.get("Authorization") or ""
        parts = header.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return None
        token = parts[1].strip()
        return token or None

    def _ios_authenticate(self, conn) -> dict[str, Any]:
        token = self._ios_token()
        if token is None:
            raise ios_devices.AuthError(401, "authentication required")
        device = ios_devices.authenticate(conn, token)
        # Expired idempotency receipts can carry a plaintext watch token, so the bounded
        # watch-mint receipt must not linger after its window. Every authenticated iOS
        # request opportunistically removes expired receipts.
        ios_workflow.prune_receipts(conn, ios_workflow.now_iso())
        return device

    def _ios_get(self, path: str) -> None:
        """Serve one authenticated read-only iOS request.

        Routes are grouped by feature family; each returns the iOS response envelope.
        """
        # Authentication runs before route dispatch: an unknown iOS path is 401 without a
        # token and 404 with one, so the facade does not become a route oracle.
        try:
            with db.Store(self.db_path) as store:
                device = self._ios_authenticate(store.connection)
                conn = store.connection
                if path == "/api/ios/v1/devices":
                    devices = ios_devices.list_devices(conn)
                    if device["kind"] == "watch":
                        devices = [d for d in devices if d["device_id"] == device["device_id"]]
                    payload = {"devices": devices}
                elif path == "/api/ios/v1/bootstrap":
                    payload = {
                        "api_version": IOS_API_VERSION,
                        "server_id": self._with_conn(server_identity.server_id),
                        **_ios_clock(),
                        "capabilities": _ios_capabilities(),
                    }
                elif path == "/api/ios/v1/intelligence/weekly-review":
                    payload = intelligence_api.weekly_review(self.db_path, device, self.path)
                elif path == "/api/ios/v1/intelligence/overview":
                    payload = intelligence_api.overview(self.db_path, device, self.path)
                elif path.startswith("/api/ios/v1/intelligence/exercises/") \
                        and path.endswith("/progression"):
                    exercise_id = path[
                        len("/api/ios/v1/intelligence/exercises/"):-len("/progression")
                    ].strip("/")
                    payload = intelligence_api.progression(
                        self.db_path, exercise_id, device, self.path
                    )
                elif path == "/api/ios/v1/intelligence/session-details":
                    payload = intelligence_api.session_details(self.db_path, device, self.path)
                elif path == "/api/ios/v1/intelligence/session-review-facts":
                    payload = intelligence_api.session_review_facts(
                        self.db_path, device, self.path
                    )
                elif path == "/api/ios/v1/intelligence/prescription":
                    payload = intelligence_api.prescription(self.db_path, device, self.path)
                elif path == "/api/ios/v1/intelligence/programme-summary":
                    payload = intelligence_api.programme_summary(self.db_path, device, self.path)
                elif path == "/api/ios/v1/intelligence/longevity":
                    payload = intelligence_api.longevity(self.db_path, device, self.path)
                elif path == "/api/ios/v1/intelligence/adherence":
                    payload = intelligence_api.adherence(self.db_path, device, self.path)
                elif path == "/api/ios/v1/healthkit/activity/summary":
                    query = parse_qs(urlparse(self.path).query)
                    weeks = int(query.get("weeks", ["12"])[0])
                    as_of = query.get("as_of", [None])[0]
                    include_tiz = query.get("tiz", ["0"])[0] not in ("0", "", "false")
                    include_patterns = query.get("patterns", ["0"])[0] not in ("0", "", "false")
                    # Assign, do not send: the route tail sends once. Sending here as well made
                    # the tail raise UnboundLocalError after the response had already gone out.
                    payload = self._with_conn(
                        lambda c: self._ios_activity_summary(
                            c, weeks, as_of,
                            include_tiz=include_tiz,
                            include_patterns=include_patterns,
                        )
                    )
                elif path == "/api/ios/v1/today":
                    # GET is observational: idle abandonment is performed by explicit
                    # mutation/start paths, never as a side effect of reading Today.
                    clock = _ios_clock()
                    plan_payload = self._ios_plan_payload(conn, device)
                    live_plan = None
                    plan_row = ios_workflow.current_plan(
                        conn,
                        ios_workflow.pairing_device_id(conn, device["device_id"]),
                    )
                    if plan_row is not None and plan_row.get("plan_json"):
                        try:
                            live_plan = json.loads(plan_row["plan_json"])
                        except (TypeError, ValueError):
                            live_plan = None
                    active_workout = workout.active_workout(conn)
                    programme_context = programme_feature.header(
                        conn, clock["server_date"], live_plan=live_plan
                    )
                    illness_state = illness_feature.state(conn, clock["server_date"])
                    payload = {
                        "date": clock["server_date"],
                        # MOD-ILL-001: Today renders the episode controls from this read, so an
                        # episode must be visible without an issued plan to preview.
                        "illness": illness_state,
                        "active_workout": active_workout,
                        # R7: lets a cold launch render the plan area in one round trip.
                        # The client still reconciles against plans/current, which is the
                        # authoritative read (contract §6).
                        "plan": plan_payload,
                        # WP4: read-only programme context, additive.
                        "programme_header": programme_context,
                        # One server-chosen coaching cue for Today and the daily reminder.
                        # Additive and optional: old clients ignore it.
                        "coaching": coaching_feature.daily(
                            conn,
                            on_date=clock["server_date"],
                            plan=plan_payload.get("plan"),
                            programme=programme_context,
                            active_session=active_workout is not None,
                            illness=bool(illness_state.get("active")),
                        ),
                    }
                elif path == "/api/ios/v1/plans/current":
                    payload = self._ios_plan_payload(conn, device)
                elif path == "/api/ios/v1/history":
                    params = _ios_history_params(
                        parse_qs(urlparse(self.path).query, keep_blank_values=True)
                    )
                    payload = history.list_sessions(conn, **params)
                elif path.startswith("/api/ios/v1/exercises/"):
                    tail = unquote(path[len("/api/ios/v1/exercises/"):]).strip("/")
                    query = parse_qs(urlparse(self.path).query, keep_blank_values=True)
                    if tail.endswith("/history"):
                        exercise_id = tail[:-len("/history")].strip("/")
                        payload = self._ios_exercise_history(
                            conn, exercise_id,
                            limit=int(query.get("limit", ["20"])[0]),
                            offset=int(query.get("offset", ["0"])[0]),
                        )
                    else:
                        payload = self._ios_exercise_detail(conn, tail)
                    if payload is None:
                        self._error(404, "exercise not found")
                        return
                elif path == "/api/ios/v1/reference-bundle":
                    self._ios_reference_bundle()
                    return
                elif path == "/api/ios/v1/exercises":
                    payload = {
                        "exercises": sorted(
                            (
                                {
                                    "id": key,
                                    "display": str(value.get("display") or key),
                                    "pattern": value.get("pattern"),
                                }
                                for key, value in exercises.taxonomy().entities.items()
                            ),
                            key=lambda row: (row["display"], row["id"]),
                        )
                    }
                elif path.startswith("/api/ios/v1/history/"):
                    session_id = unquote(path.rsplit("/", 1)[-1]).strip()
                    if not session_id:
                        self._error(404, "not found")
                        return
                    try:
                        payload = history.detail(conn, session_id)
                    except ValueError:
                        self._error(404, "session not found")
                        return
                elif path.startswith("/api/ios/v1/workouts/") and path.endswith("/summary"):
                    workout_id = unquote(
                        path[len("/api/ios/v1/workouts/"):-len("/summary")]
                    ).strip("/")
                    if not workout_id:
                        self._error(404, "not found")
                        return
                    try:
                        payload = {
                            "summary": workout.summary(
                                conn, workout_id, include_ratios=False
                            )
                        }
                    except workout.WorkoutNotCompleted as exc:
                        self._error(409, str(exc))
                        return
                    except ValueError:
                        self._error(404, "workout not found")
                        return
                elif path.startswith("/api/ios/v1/workouts/") and path.endswith("/execution"):
                    workout_id = unquote(
                        path[len("/api/ios/v1/workouts/"):-len("/execution")]
                    ).strip("/")
                    # Do not mutate workout state while serving an execution GET.
                    payload = workout_execution.analytics(
                        conn, workout_id, device["device_id"], require_owner=False
                    )
                    if payload is None:
                        self._error(404, "workout not found")
                        return
                    data = workout.get(conn, workout_id)
                    if data is not None:
                        config = ios_config.load_config()
                        last = data.get("last_activity_at")
                        stale = False
                        if last:
                            try:
                                last_dt = datetime.datetime.fromisoformat(
                                    str(last).replace("Z", "+00:00")
                                )
                                stale = (
                                    datetime.datetime.now(datetime.UTC) - last_dt
                                ).total_seconds() >= config.idle_warn_seconds
                            except ValueError:
                                stale = False
                        payload.update({
                            "owner_device_id": data.get("owner_device_id"),
                            "plan_revision": data.get("plan_revision", 0),
                            "last_activity_at": last,
                            "stale": stale,
                            # The frozen plan and the current execution view, so a watch can
                            # refresh without a second request (contract §10, DEC-RESOLVER-23).
                            "plan": data.get("plan"),
                            "execution": workout.execution_view(conn, workout_id),
                        })
                elif path == "/api/ios/v1/progress":
                    params = _ios_progress_params(
                        parse_qs(urlparse(self.path).query, keep_blank_values=True)
                    )
                    payload = progress_feature.dashboard(
                        conn, params["date"], weeks=params["weeks"]
                    )
                else:
                    self._error(404, "not found")
                    return
                self._json(200, payload)
        except ios_devices.AuthError as exc:
            self._error(exc.status, exc.message, code=exc.code)
        except intelligence_api.RouteError as exc:
            self._error(exc.status, exc.message)
        except FieldError as exc:
            self._error(400, str(exc), exc.fields)
        except schedule_mod.NoSessionAvailable as exc:
            self._no_session_available(exc)
        except (ValueError, KeyError) as exc:
            self._error(400, str(exc))
        except Exception as exc:
            self._unhandled(exc, f"iOS GET {path}")

    def _ios_exercise_detail(self, conn, exercise_id: str) -> dict | None:
        """Read-only exercise configuration and the existing e1RM series."""
        return exercise_reference.detail(conn, exercise_id)

    def _ios_exercise_note(
        self, conn, device: dict, exercise_id: str, body: dict
    ) -> dict:
        """Set or clear one exercise's setup note from the paired iPhone."""
        self._ios_closed_fields(body, {"note"})
        if "note" not in body:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "note is required",
                fields={"note": "required"},
            )
        try:
            exercise_notes.normalize_note(body.get("note"))
        except ValueError as exc:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", str(exc),
                fields={"note": "must be a string of at most 2000 characters"},
            ) from exc
        try:
            return exercise_notes.set_note(
                conn, exercise_id, body.get("note"),
                device_id=device.get("device_id"),
            )
        except LookupError:
            raise ios_workflow.IOSWorkflowError(
                404, "exercise_not_found", "exercise not found"
            ) from None

    def _ios_exercise_history(
        self, conn, exercise_id: str, *, limit: int, offset: int
    ) -> dict | None:
        return exercise_reference.history(conn, exercise_id, limit=limit, offset=offset)

    def _ios_reference_bundle(self) -> None:
        """Serve the assembled bundle, or say how long until it exists.

        503 with Retry-After is part of the contract: the first build is tens of seconds of
        server work, and the phone polls rather than falling back to the old sweep.
        """
        service = getattr(self.server, "reference_bundle", None)
        if service is None:
            self._json(503, {
                "error": "the reference bundle is not available",
                "code": "bundle_unavailable",
            }, headers={"Retry-After": "5"})
            return
        # An unchanged bundle answers 304: the phone already holds it and nothing moved. "Nothing
        # moved" is checked against the data, not only the build time, or a phone holding the
        # current bundle would be told 304 forever after the data under it changed.
        etag = service.etag()
        if_none_match = self.headers.get("If-None-Match")
        conditional = bool(
            if_none_match and etag and if_none_match.strip(chr(34)) == etag
        )
        if conditional and not service.stale():
            self._send(
                304, b"", "application/json; charset=utf-8",
                headers={"ETag": chr(34) + etag + chr(34)},
            )
            return
        try:
            bundle, _ = service.snapshot()
        except RuntimeError as exc:
            self._json(503, {
                "error": str(exc),
                "code": "bundle_build_failed",
            }, headers={"Retry-After": "5"})
            return
        if bundle is None:
            self._json(503, {
                "error": "the reference bundle is being assembled",
                "code": "bundle_building",
            }, headers={"Retry-After": "2"})
            return
        if conditional and bundle.get("stale"):
            # The caller asked whether its copy is current. It is not, and the rebuild it needs is
            # already running, so it waits a moment rather than keeping a copy it knows is old.
            self._json(503, {
                "error": "the reference bundle is being refreshed",
                "code": "bundle_building",
            }, headers={"Retry-After": "2"})
            return
        query = parse_qs(urlparse(self.path).query)
        since = (query.get("since") or [None])[0]
        if since:
            delta = service.delta(since)
            if delta is not None:
                bundle = delta
        self._json(200, bundle, headers={"ETag": chr(34) + bundle["as_of"] + chr(34)})

    def _ios_pair(self) -> None:
        # The pairing exchange is the only unauthenticated iOS route. It is the one place a
        # code and a token exist in plaintext, and neither is written to a log or error body.
        try:
            body = self._body()
            pairing = self._with_conn(lambda c: ios_devices.pair(
                c, code=body.get("code"), label=body.get("label"),
                idempotency_key=self.headers.get("Idempotency-Key"),
            ))
            self._json(200, {
                "api_version": IOS_API_VERSION,
                "device": pairing["device"],
                "token": pairing["token"],
                # The client keys its caches on this rather than on the address it reached us by.
                "server_id": self._with_conn(server_identity.server_id),
                **_ios_clock(),
            })
        except RequestError as exc:
            if exc.close:
                self.close_connection = True
            self._error(exc.status, exc.message, code=exc.code)
        except ios_devices.PairingError as exc:
            self._error(exc.status, exc.message, exc.fields, code=exc.code)
        except FieldError as exc:
            self._error(400, str(exc), exc.fields)
        except (ValueError, KeyError) as exc:
            self._error(400, str(exc))
        except Exception as exc:
            self._unhandled(exc, "iOS POST /pair")

    def _ios_post(self) -> None:
        """Serve one authenticated mutating iOS request.

        Mutations require the pairing's mutation capability and an idempotency key. The route table
        is grouped by feature family; each branch delegates to a validated handler.
        """
        path = unquote(urlparse(self.path).path)

        try:
            with db.Store(self.db_path) as store:
                device = self._ios_authenticate(store.connection)
                conn = store.connection
                if path == "/api/ios/v1/devices/watch":
                    config = self._ios_require_mutations()
                    self._ios_mint_watch(conn, device, config)
                elif path == "/api/ios/v1/healthkit/readiness":
                    config = self._ios_require_mutations()
                    body = self._body()
                    self._ios_mutation(
                        conn, device, path, body, config,
                        self._ios_healthkit_readiness, preserved=True,
                    )
                elif path == "/api/ios/v1/healthkit/workouts":
                    config = self._ios_require_mutations()
                    body = self._body()
                    self._ios_mutation(
                        conn, device, path, body, config,
                        self._ios_healthkit_workouts, preserved=True,
                    )
                elif path == "/api/ios/v1/healthkit/samples":
                    config = self._ios_require_mutations()
                    body = self._body()
                    self._ios_mutation(
                        conn, device, path, body, config,
                        self._ios_healthkit_samples, preserved=True,
                    )
                elif path == "/api/ios/v1/prescriptions":
                    config = self._ios_require_mutations()
                    body = self._body()
                    # R7: validated now, built by the dispatcher. 202 so the phone does not
                    # sit on a socket for the length of a resolver build.
                    self._ios_mutation(
                        conn, device, path, body, config, self._ios_prescription,
                        status=202, preserved=True,
                    )
                elif path == "/api/ios/v1/illness":
                    config = self._ios_require_mutations()
                    body = self._body()
                    self._ios_mutation(conn, device, path, body, config, self._ios_illness,
                                       preserved=True)
                elif path == "/api/ios/v1/plans/suggest":
                    self._ios_phone_plan_action(device, "plans/suggest")
                    self._ios_require_mutations()
                    body = self._body()
                    self._ios_closed_fields(
                        body, {"issued_plan_id", "messages", "health_consent"}
                    )
                    issued_plan_id = body.get("issued_plan_id")
                    if not isinstance(issued_plan_id, str) or not issued_plan_id.strip():
                        raise FieldError(
                            "issued_plan_id is required",
                            {"issued_plan_id": "required"},
                        )
                    preserved = ios_workflow.resolve_preserved_pairing(
                        conn, self.headers.get(ios_workflow.PRESERVED_PAIRING_HEADER)
                    )
                    self._ios_plan_owner(
                        conn, device, issued_plan_id.strip(), preserved
                    )
                    self._json(200, self._suggest_plan(conn, body))
                elif path == "/api/ios/v1/plans/amend":
                    self._ios_phone_plan_action(device, "plans/amend")
                    config = self._ios_require_mutations()
                    body = self._body()
                    self._ios_mutation(
                        conn, device, path, body, config, self._ios_amend_plan,
                        preserved=True,
                    )
                elif path == "/api/ios/v1/deload/decision":
                    config = self._ios_require_mutations()
                    body = self._body()
                    self._ios_mutation(
                        conn, device, path, body, config, self._ios_deload_decision, preserved=True,
                    )
                elif path == "/api/ios/v1/deload/postpone":
                    config = self._ios_require_mutations()
                    body = self._body()
                    self._ios_mutation(
                        conn, device, path, body, config, self._ios_postpone_deload, preserved=True,
                    )
                elif path.startswith("/api/ios/v1/exercises/") and path.endswith("/note"):
                    exercise_id = path[
                        len("/api/ios/v1/exercises/"):-len("/note")
                    ].strip("/")
                    if not exercise_id:
                        self._error(404, "not found")
                        return
                    config = self._ios_require_mutations()
                    body = self._body()
                    self._ios_mutation(
                        conn, device, path, body, config,
                        lambda c, d, payload, eid=exercise_id: self._ios_exercise_note(
                            c, d, eid, payload
                        ),
                        preserved=True,
                    )
                elif path == "/api/ios/v1/workouts":
                    config = self._ios_require_mutations()
                    body = self._body()
                    self._ios_mutation(
                        conn, device, path, body, config, self._ios_start,
                        preserved=True,
                    )
                elif path == "/api/ios/v1/workouts/manual-recovery":
                    # Phone bearer only: the watch commits execution through the phone,
                    # and a whole recovered session is execution. Same 403 contract as
                    # the watch read-only workout actions.
                    if device["kind"] != "phone":
                        raise ios_workflow.IOSWorkflowError(
                            403, "watch_read_only",
                            "the watch commits execution through the phone",
                            details={"action": "manual-recovery"},
                        )
                    config = self._ios_require_mutations()
                    body = self._body()
                    self._ios_mutation(
                        conn, device, path, body, config,
                        self._ios_manual_recovery,
                        status=201, preserved=True,
                    )
                else:
                    parts = [part for part in path.split("/") if part]
                    if len(parts) == 6 and parts[:4] == ["api", "ios", "v1", "workouts"]:
                        workout_id = parts[4]
                        action = parts[5]
                        self._ios_watch_read_only(device, action)
                        handlers = {
                            "sets": self._ios_workout_set,
                            "remove-set": self._ios_workout_remove_set,
                            "update-set": self._ios_workout_update_set,
                            "execution-events": self._ios_workout_execution_events,
                            "execution": self._ios_workout_execution_change,
                            "form": self._ios_workout_form,
                            "complete": self._ios_workout_complete,
                            "abandon": self._ios_workout_abandon,
                            "reconciliation": self._ios_workout_reconciliation,
                        }
                        handler = handlers.get(action)
                        if handler is None:
                            self._error(404, "not found")
                            return
                        config = self._ios_require_mutations()
                        body = self._body()
                        if action in {"execution-events", "execution"}:
                            device_id = device["device_id"]
                            handler_fn = (
                                self._ios_workout_execution_events
                                if action == "execution-events"
                                else self._ios_workout_execution_change
                            )
                            self._ios_workout_mutation(
                                conn, device, path, body, config, workout_id,
                                lambda c, wid, payload, did=device_id,
                                        fn=handler_fn: fn(c, wid, payload, did),
                                access="phone",
                                # Telemetry is observational and bounded by the session's own
                                # timestamps, so it may arrive after completion (WP2a). A late
                                # addition is real work done before the phone finished, and the
                                # window decides whether it may still land (§22.5 P4). A
                                # substitution after completion keeps its old 409.
                                allow_completed=(
                                    action == "execution-events"
                                    or (action == "execution"
                                        and body.get("change") == "addition")
                                ),
                            )
                            return
                        if action == "complete":
                            # The completing device is recorded with a late finish instant.
                            # Preserved replay may replay a finish whose receipt expired after
                            # the session completed; the handler acknowledges that case and
                            # keeps the ordinary 409 for a non-preserved completed session.
                            self._ios_workout_mutation(
                                conn, device, path, body, config, workout_id,
                                lambda c, wid, payload, did=device["device_id"]:
                                    self._ios_workout_complete(
                                        c, wid, payload, device_id=did
                                    ),
                                access="phone",
                                allow_completed=True,
                            )
                            return
                        self._ios_workout_mutation(
                            conn, device, path, body, config, workout_id, handler,
                            access="any" if action == "abandon" else "phone",
                            # A set may arrive after completion, inside the reconciliation
                            # window; the model decides whether it applies (D8).
                            allow_completed=action in {
                                "sets", "remove-set", "update-set", "reconciliation",
                                "form", "execution-events",
                            },
                            # Abandon is a terminal safety valve: an expired-receipt replay
                            # against an already-abandoned session succeeds with its state.
                            allow_abandoned=action == "abandon",
                        )
                    else:
                        self._error(404, "not found")
        except RequestError as exc:
            if exc.close:
                self.close_connection = True
            self._error(exc.status, exc.message, code=exc.code)
        except ios_devices.AuthError as exc:
            self._error(exc.status, exc.message, code=exc.code)
        except ios_workflow.IOSWorkflowError as exc:
            self._ios_workflow_error(exc)
        except FieldError as exc:
            self._error(400, str(exc), exc.fields)
        except start_guard.ConstraintCheckUnavailable as exc:
            # 503: the phone keeps the start and retries; nothing was decided.
            self._ios_workflow_error(ios_workflow.IOSWorkflowError(
                503, "constraint_check_unavailable", str(exc),
            ))
        except schedule_mod.NoSessionAvailable as exc:
            self._no_session_available(exc)
        except (ValueError, KeyError) as exc:
            self._error(400, str(exc))
        except Exception as exc:
            self._unhandled(exc, f"iOS POST {path}")

    def _ios_workflow_error(self, exc: ios_workflow.IOSWorkflowError) -> None:
        payload: dict[str, Any] = {"error": exc.message, "code": exc.code}
        if exc.fields:
            payload["fields"] = exc.fields
        if exc.details:
            payload["details"] = exc.details
        preserved_pairing = getattr(self, "preserved_pairing_id", None)
        suffix = (
            f" preserved_pairing={preserved_pairing}" if preserved_pairing else ""
        )
        print(
            f"HTTP {exc.status} {urlparse(self.path).path}: {exc.message} "
            f"({exc.code}){suffix}",
            file=sys.stderr, flush=True,
        )
        self._json(exc.status, payload)

    def _ios_idle_sweep(self, conn) -> int:
        config = ios_config.load_config()
        cutoff = ios_workflow.iso(
            ios_workflow.now() - datetime.timedelta(seconds=config.idle_abandon_seconds)
        )
        return workout.abandon_stale(conn, cutoff)

    def _ios_require_mutations(self) -> ios_config.IOSConfig:
        config = ios_config.load_config()
        if not config.mutations_enabled:
            raise ios_workflow.IOSWorkflowError(
                503, "ios_mutations_disabled",
                "iOS writes are disabled on this server",
            )
        return config

    @staticmethod
    def _ios_phone_plan_action(device: dict, action: str) -> None:
        """Refuse plan suggestion or amendment from a watch credential."""
        if device["kind"] != "phone":
            raise ios_workflow.IOSWorkflowError(
                403, "watch_read_only",
                "plan changes are made on the phone",
                details={"action": action},
            )

    def _ios_plan_owner(
        self, conn, device: dict, issued_plan_id: str, preserved_pairing: str | None
    ) -> None:
        """Refuse a plan id this pairing does not own, as though it did not exist.

        A plan belongs to the pairing. A validated preserved pairing still names a retired
        pairing's live plan, but the amendment itself still requires the plan to be live, ready
        and current.
        """
        row = ios_workflow.get_plan(conn, issued_plan_id, device["device_id"])
        caller_pairing = ios_workflow.pairing_device_id(conn, device["device_id"])
        if row is None or row["pairing_device_id"] not in {
            caller_pairing, preserved_pairing,
        }:
            raise ios_workflow.IOSWorkflowError(
                404, "plan_not_found", "issued plan not found"
            )

    def _ios_amend_plan(self, conn, device: dict, body: dict) -> dict:
        """Apply one validated amendment for this pairing and issue a replacement plan."""
        issued_plan_id = body.get("issued_plan_id")
        if not isinstance(issued_plan_id, str) or not issued_plan_id.strip():
            raise FieldError(
                "issued_plan_id is required", {"issued_plan_id": "required"}
            )
        preserved_pairing, _caller_pairing = self._ios_preserved_context()
        self._ios_plan_owner(
            conn, device, issued_plan_id.strip(), preserved_pairing
        )
        try:
            return plan_amendments.amend_plan(conn, body)
        except plan_amendments.PlanAmendmentError as exc:
            raise ios_workflow.IOSWorkflowError(
                exc.status, exc.code or "plan_amendment_failed", exc.message
            ) from exc

    @staticmethod
    def _ios_closed_fields(body: dict, allowed: set[str]) -> None:
        unknown = sorted(set(body) - allowed)
        if unknown:
            raise ios_workflow.IOSWorkflowError(
                400, "unknown_field",
                "unknown field(s): " + ", ".join(unknown),
                fields={key: "not accepted" for key in unknown},
            )

    def _ios_preserved_context(self) -> tuple[str | None, str | None]:
        """(validated preserved pairing, caller pairing) for the current mutation request.

        `_ios_mutation` resolves both once before idempotency lookup and leaves them on the
        handler instance, which serves one connection's requests sequentially. The preserved
        pairing is reset to None at the start of every mutation, so it never leaks across
        requests.
        """
        return (
            getattr(self, "preserved_pairing_id", None),
            getattr(self, "caller_pairing_id", None),
        )

    def _ios_mutation(self, conn, device: dict, route: str, body: dict,
                      config: ios_config.IOSConfig, callback, *,
                      status: int = 200, preserved: bool = False,
                      require_key: bool = True,
                      receipt_ttl_seconds: int | None = None) -> None:
        # Optional preserved-replay context (WP1, plan 4.3). The header is not a credential and
        # sits outside the body, so an operation's request hash stays stable across re-pairing.
        # Every authenticated mutation route honours it except watch minting, which mints a new
        # credential rather than replaying captured work.
        self.preserved_pairing_id = None
        # The normalized Idempotency-Key is exposed to handlers that keep a durable backstop
        # beyond the finite receipt table (indexless sets reuse their original set index).
        self._ios_operation_id = None
        self.caller_pairing_id = ios_workflow.pairing_device_id(
            conn, device["device_id"]
        )
        raw_key = self.headers.get("Idempotency-Key")
        if raw_key is None:
            if require_key:
                raise ios_workflow.IOSWorkflowError(
                    400, "idempotency_key_required",
                    "Idempotency-Key header is required",
                )
            # Keyless callers keep the pre-idempotency behaviour: execute once, store no
            # receipt. A supplied key gets the full receipt-replay contract below.
            result = callback(conn, device, body)
            if isinstance(result, tuple):
                status, result = result
            self._json(status, result)
            return
        try:
            operation_id = ios_workflow.normalize_operation_id(raw_key)
        except ValueError as exc:
            raise ios_workflow.IOSWorkflowError(
                400, "idempotency_key_invalid", str(exc)
            ) from exc
        self._ios_operation_id = operation_id
        preserved_pairing = (
            ios_workflow.resolve_preserved_pairing(
                conn, self.headers.get(ios_workflow.PRESERVED_PAIRING_HEADER)
            )
            if preserved
            else None
        )
        self.preserved_pairing_id = preserved_pairing
        # Resolve receipts across the current device and, for preserved work, the old pairing
        # lineage. Storing under the preserved pairing too is what stops a second re-pairing
        # from failing to recognise an operation committed by the first new pairing.
        receipt_devices = ios_workflow.receipt_devices(
            conn, device["device_id"], preserved_pairing
        )
        store_devices = ios_workflow.receipt_store_devices(
            device["device_id"], preserved_pairing
        )
        digest = ios_workflow.request_hash(body)
        replay = None
        result = None
        receipt_race = False
        try:
            # BEGIN IMMEDIATE serializes the receipt check with the mutation. A concurrent
            # duplicate waits here, then sees the first request's committed receipt and
            # replays it instead of executing the callback a second time.
            with db.transaction(conn):
                existing = ios_workflow.find_receipt(
                    conn, receipt_devices, operation_id
                )
                if existing is not None:
                    if existing["route"] != route or existing["request_hash"] != digest:
                        raise ios_workflow.IOSWorkflowError(
                            409, "idempotency_conflict",
                            "Idempotency-Key was already used for a different request",
                        )
                    replay = (
                        int(existing["response_status"]),
                        json.loads(existing["response_json"]),
                    )
                else:
                    created = ios_workflow.now()
                    result = callback(conn, device, body)
                    # A handler may answer a different success status than the route
                    # default (manual recovery: 201 created, 200 already recovered);
                    # the receipt stores the status actually returned so a replay
                    # reproduces it exactly.
                    if isinstance(result, tuple):
                        status, result = result
                    retention = (
                        datetime.timedelta(seconds=receipt_ttl_seconds)
                        if receipt_ttl_seconds is not None
                        else datetime.timedelta(days=config.receipt_retention_days)
                    )
                    try:
                        for receipt_device in store_devices:
                            ios_workflow.store_receipt(
                                conn,
                                device_id=receipt_device,
                                operation_id=operation_id,
                                route=route,
                                digest=digest,
                                status=status,
                                payload=result,
                                created_at=ios_workflow.iso(created),
                                expires_at=ios_workflow.iso(created + retention),
                            )
                    except sqlite3.IntegrityError:
                        # A second process could still win the insert; roll back this
                        # transaction and replay the winner's committed receipt.
                        receipt_race = True
                        raise
                    ios_workflow.prune_receipts(conn, ios_workflow.iso(created))
        except sqlite3.IntegrityError:
            if not receipt_race:
                raise
            existing = ios_workflow.find_receipt(
                conn, receipt_devices, operation_id
            )
            if existing is None:
                raise
            if existing["route"] != route or existing["request_hash"] != digest:
                raise ios_workflow.IOSWorkflowError(
                    409, "idempotency_conflict",
                    "Idempotency-Key was already used for a different request",
                ) from None
            replay = (
                int(existing["response_status"]),
                json.loads(existing["response_json"]),
            )
        if preserved_pairing is not None:
            # Audit record: no schema row is added, so the server log names the preserved
            # pairing and the committing device for every preserved operation. Straight to
            # stderr, like the other operational audit lines: the request journal is where an
            # operator looks.
            print(
                f"iOS preserved replay: device={device['device_id']} "
                f"preserved_pairing={preserved_pairing} route={route} "
                f"operation_id={operation_id} "
                f"outcome={'replayed' if replay is not None else 'committed'}",
                file=sys.stderr, flush=True,
            )
        if replay is not None:
            status, payload = replay
            self._json(
                status, payload,
                headers={ios_workflow.RECEIPT_REPLAY_HEADER: "true"},
            )
            return
        self._json(status, result)

    # The watch commits through the phone (D3, D12): its credential is read-only for execution.
    # Abandon is deliberately not on this list — it is the safety valve that keeps a lost phone
    # from stranding an open session.
    WATCH_READ_ONLY_ACTIONS = frozenset({
        "sets", "update-set", "remove-set", "execution",
        "execution-events", "form", "complete", "reconciliation",
    })

    def _ios_watch_read_only(self, device: dict, action: str) -> None:
        if device["kind"] == "watch" and action in self.WATCH_READ_ONLY_ACTIONS:
            raise ios_workflow.IOSWorkflowError(
                403, "watch_read_only",
                "the watch commits execution through the phone",
                details={"action": action},
            )

    def _ios_workout_mutation(self, conn, device: dict, route: str, body: dict,
                              config: ios_config.IOSConfig, workout_id: str,
                              handler, *, access: str = "owner",
                              allow_completed: bool = False,
                              allow_abandoned: bool = False) -> None:
        def callback(c, _device, payload):
            # A retry whose response was lost must replay its stored receipt before the
            # workout state (possibly completed/abandoned) is re-checked.
            _ = self._ios_workout(
                c, workout_id,
                allow_completed=allow_completed,
                allow_abandoned=allow_abandoned,
            )
            # owner_device_id is provenance only. Any non-revoked device of the pairing may
            # write; the route-level phone check below is about plan edits, not ownership.
            if access == "phone" and device["kind"] != "phone":
                raise ios_workflow.IOSWorkflowError(
                    403, "not_phone", "only the phone may edit the plan"
                )
            return handler(c, workout_id, payload)

        try:
            self._ios_mutation(
                conn, device, route, body, config, callback, preserved=True,
            )
        except reconciliation.Rejected as exc:
            # Applicable window, inapplicable event: preserve it and say why, without pretending
            # it was a closed window.
            with db.transaction(conn):
                payload = dict(exc.payload)
                payload.setdefault("reason", exc.reason)
                # Provenance travels with the rejection: a refused event must still name the
                # device that produced it.
                payload.setdefault("device_id", device["device_id"])
                reconciliation.record_rejection(conn, workout_id, payload)
            raise ios_workflow.IOSWorkflowError(
                409, "late_event_rejected", str(exc),
                details={"workout_id": workout_id, "reason": exc.reason},
            ) from exc
        except reconciliation.WindowClosed as exc:
            # The rejected transaction has already rolled back, so the arrival is preserved here,
            # in its own transaction: a late set that missed the window is never deleted (D8).
            with db.transaction(conn):
                payload = dict(exc.payload)
                payload.setdefault("device_id", device["device_id"])
                reconciliation.record_rejection(conn, workout_id, payload)
            raise ios_workflow.IOSWorkflowError(
                409, "reconciliation_window_closed",
                "this workout's reconciliation window has closed",
                details={"workout_id": workout_id},
            ) from exc

    @staticmethod
    def _ios_healthkit_optional_text(sample: dict, index: int, key: str, limit: int):
        raw = sample.get(key)
        if raw is None:
            return None
        if not isinstance(raw, str):
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", f"{key} must be a string",
                fields={f"samples[{index}].{key}": "must be a string"},
            )
        text = raw.strip()
        if not text:
            return None
        if len(text) > limit:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", f"{key} is too long",
                fields={f"samples[{index}].{key}": f"at most {limit} characters"},
            )
        return text


    # --- HealthKit activity (C2) ------------------------------------------------------------
    #
    # Two routes, not one: a sample cannot be attached before its workout exists, and keeping them
    # separate means each is idempotent on its own key even when the phone retries only the second
    # half. Identity is the HealthKit UUID; the export path uses a content key instead, and the two
    # never meet because nothing before history_cutoff is uploaded here.

    IOS_ACTIVITY_MAX_WORKOUTS = 200
    IOS_ACTIVITY_MAX_SAMPLES = 5000

    def _log_activity_rejection(self, kind: str, key: bytes, reason: str) -> None:
        """Record a per-item 200 rejection in the server log.

        The phone only receives the rejected key, so without this line the field that conflicted
        is lost with the exception. Go straight to stderr (the same reason `_error` prints).
        Values are never included: a conflict names the immutable fields, and a malformed row is reduced by the caller to the rule before any value.
        """
        print(
            f"HTTP 200 {urlparse(self.path).path}: rejected {kind} {key.hex()}: {reason}",
            file=sys.stderr,
            flush=True,
        )

    def _ios_healthkit_workouts(self, conn, device: dict, body: dict) -> dict:
        items = body.get("workouts")
        if not isinstance(items, list) or not items:
            raise FieldError("workouts must be a non-empty list")
        if len(items) > self.IOS_ACTIVITY_MAX_WORKOUTS:
            raise FieldError(
                f"at most {self.IOS_ACTIVITY_MAX_WORKOUTS} workouts per request"
            )
        cutoff = cardio.get_sync_state(conn, "history_cutoff")
        created = existing = rejected = 0
        rejected_keys: list[str] = []
        for item in items:
            if not isinstance(item, dict):
                raise FieldError("each workout must be an object")
            key = self._ios_activity_key(item.get("key"))
            # History is the export's business (DEC-CARDIO-18). A pre-cutoff workout sent here would
            # duplicate an export row under a second key, which is what forced the rebuild.
            if cutoff and str(item.get("started_at") or "") < cutoff:
                rejected += 1
                rejected_keys.append(key.hex())
                self._log_activity_rejection("workout", key, "started_at before history_cutoff")
                continue
            try:
                _row, new = cardio.record_workout(
                    conn,
                    external_key=key,
                    origin="healthkit",
                    activity_type=str(item.get("activity_type") or ""),
                    started_at=cast(str, item.get("started_at")),
                    ended_at=cast(str, item.get("ended_at")),
                    duration_s=int(item.get("duration_s") or 0),
                    source_name=str(item.get("source_name") or "HealthKit"),
                    source_bundle_id=item.get("source_bundle_id"),
                    timezone=item.get("timezone"),
                    avg_heart_rate=item.get("avg_heart_rate"),
                    max_heart_rate=item.get("max_heart_rate"),
                    active_energy_kj=item.get("active_energy_kj"),
                    distance_m=item.get("distance_m"),
                    avg_mets=item.get("avg_mets"),
                    srpe=item.get("srpe"),
                    imported_at=datetime.datetime.now(datetime.UTC).isoformat(),
                )
            except (cardio.CardioConflict, cardio.CardioIngestError) as exc:
                # Same per-item contract as samples: one immutable conflict or malformed workout
                # must not fail the rest of the batch. The key is returned so the phone can
                # quarantine it instead of re-sending it forever.
                rejected += 1
                rejected_keys.append(key.hex())
                if isinstance(exc, cardio.CardioConflict):
                    reason = str(exc)
                else:
                    # A validation message can quote the rejected value; keep the rule only.
                    reason = str(exc).split(":", 1)[0] or type(exc).__name__
                self._log_activity_rejection("workout", key, reason)
                continue
            created += int(new)
            existing += int(not new)
        if created:
            trigger(conn, JOB_CARDIO_LINK)
        return {
            "workouts": len(items),
            "created": created,
            "existing": existing,
            "rejected": rejected,
            "rejected_keys": rejected_keys,
        }

    def _ios_healthkit_samples(self, conn, device: dict, body: dict) -> dict:
        """Samples and standalone metrics travel together: one call per sync.

        They land in different tables -- samples beside their workout, metrics as periodic
        measurements -- but the phone should not have to know that.
        """
        metrics = body.get("metrics")
        metric_result = self._ios_healthkit_metrics(conn, metrics) if metrics is not None else {}
        items = body.get("samples")
        if not isinstance(items, list) or not items:
            if metrics:
                return {
                    "samples": 0,
                    "created": 0,
                    "existing": 0,
                    "rejected": 0,
                    "rejected_keys": [],
                    "metrics": metric_result,
                }
            raise FieldError("samples must be a non-empty list")
        if len(items) > self.IOS_ACTIVITY_MAX_SAMPLES:
            raise FieldError(f"at most {self.IOS_ACTIVITY_MAX_SAMPLES} samples per request")
        created = existing = rejected = 0
        rejected_keys: list[str] = []
        heart_rate_written = False
        for item in items:
            if not isinstance(item, dict):
                # No key to return for quarantine, but one malformed row must not fail the
                # batch (or roll back the metrics that travelled with it).
                rejected += 1
                print(
                    f"HTTP 200 {urlparse(self.path).path}: rejected sample: not an object",
                    file=sys.stderr, flush=True,
                )
                continue
            try:
                sample_key = self._ios_activity_key(item.get("key"))
            except FieldError:
                rejected += 1
                print(
                    f"HTTP 200 {urlparse(self.path).path}: rejected sample: malformed key",
                    file=sys.stderr, flush=True,
                )
                continue
            try:
                workout_key = self._ios_activity_key(item.get("workout_key"))
                workout = cardio.get_workout(conn, workout_key)
                if workout is None:
                    raise FieldError("upload the workout before its samples")
            except FieldError as exc:
                # Unknown workout (or malformed workout key): reject this sample by key so
                # the phone quarantines it instead of wedging its cursor on the whole batch.
                rejected += 1
                rejected_keys.append(sample_key.hex())
                self._log_activity_rejection("sample", sample_key, str(exc))
                continue
            try:
                _row, new = cardio.record_sample(
                    conn,
                    sample_key=sample_key,
                    kind=str(item.get("kind") or ""),
                    sampled_at=cast(str, item.get("sampled_at")),
                    value=float(cast(Any, item.get("value"))),
                    unit=str(item.get("unit") or ""),
                    source_name=str(item.get("source_name") or "HealthKit"),
                    source_bundle_id=item.get("source_bundle_id"),
                    imported_at=datetime.datetime.now(datetime.UTC).isoformat(),
                    external_workout_id=workout["external_workout_id"],
                    association=str(item.get("association") or "workout"),
                )
            except (cardio.CardioConflict, cardio.CardioIngestError,
                    TypeError, ValueError) as exc:
                # One conflicting or malformed sample must not cost the rest of the batch; the
                # same defect class as a single bad metric value rejecting a whole sync. Return
                # the key so the phone can quarantine it rather than holding the cursor and
                # re-sending it forever. Validation messages can quote the rejected value, so
                # only the rule (before any colon) is logged, as on the workouts path.
                rejected += 1
                rejected_keys.append(sample_key.hex())
                if isinstance(exc, cardio.CardioConflict):
                    reason = str(exc)
                else:
                    reason = str(exc).split(":", 1)[0] or type(exc).__name__
                self._log_activity_rejection("sample", sample_key, reason)
                continue
            created += int(new)
            existing += int(not new)
            if new and str(item.get("kind") or "") == "heart_rate":
                heart_rate_written = True
        if heart_rate_written:
            # The classification cache is warmed here, in the write path, not on the next read:
            # a summary must never need a write to answer (features.cardio_metrics.summary).
            from strength_coach.features import cardio_metrics

            cardio_metrics.ensure_classification(
                conn,
                max_hr=cardio_metrics.configured_max_hr(conn, on_date=datetime.date.today().isoformat()),
            )
        payload = {
            "samples": len(items),
            "created": created,
            "existing": existing,
            "rejected": rejected,
            "rejected_keys": rejected_keys,
        }
        if metric_result:
            payload["metrics"] = metric_result
        return payload

    IOS_ACTIVITY_MAX_METRICS = 2000

    # Metrics the phone aggregates over a window before sending: steps and standing time are
    # periodic assessments, so one row per window beats a daily series whose declared
    # aggregation is a mean (config/measurements.v1.yaml).
    IOS_WINDOW_METRIC_KINDS = frozenset({"steps_per_day", "sitting_hours_per_day"})

    def _ios_healthkit_metrics(self, conn, metrics: list) -> dict:
        """Write standalone metrics; a single implausible value must not fail the whole sync.

        The batch is per-item tolerant because the alternative is worse: one out-of-range reading
        would reject months of heart-rate samples that travelled in the same request.
        """
        if not isinstance(metrics, list) or len(metrics) > self.IOS_ACTIVITY_MAX_METRICS:
            raise FieldError(f"at most {self.IOS_ACTIVITY_MAX_METRICS} metrics per request")
        written = skipped = 0
        for item in metrics:
            if not isinstance(item, dict):
                raise FieldError("each metric must be an object")
            kind = str(item.get("kind") or "")
            if kind == "vo2max":
                try:
                    created = cardio.record_vo2max(
                        conn,
                        external_id=self._ios_activity_key(item.get("key")).hex(),
                        measured_at=cast(str, item.get("measured_at")),
                        value=float(cast(Any, item.get("value"))),
                        method=str(item.get("method") or "HealthKit"),
                        noted_at=datetime.datetime.now(datetime.UTC).isoformat(),
                    )
                except cardio.CardioIngestError:
                    skipped += 1
                    continue
                written += int(created)
                continue
            if kind not in self.IOS_WINDOW_METRIC_KINDS:
                raise FieldError(f"unsupported metric kind {kind!r}")
            # A windowed assessment arrives already aggregated by the phone: one row per window,
            # keyed by the window so a re-sync of the same week is a no-op rather than a second
            # data point in a series whose aggregation is a mean.
            day = str(item.get("measured_at") or "")[:10]
            try:
                created = measurements_feature.record_once(
                    conn,
                    metric_key=kind,
                    value=float(cast(Any, item.get("value"))),
                    measured_on=day,
                    method=str(item.get("method") or "HealthKit"),
                    source="device",
                    external_id=self._ios_activity_key(item.get("key")).hex(),
                )
            except measurements_feature.MeasurementError:
                skipped += 1
                continue
            except (TypeError, ValueError):
                skipped += 1
                continue
            written += int(created)
        return {"written": written, "skipped": skipped}

    @staticmethod
    def _ios_activity_key(value) -> bytes:
        text = str(value or "").strip()
        try:
            key = bytes.fromhex(text)
        except ValueError as exc:
            raise FieldError("key must be hex") from exc
        # 16 bytes is a HealthKit UUID (what the phone sends); 32 is a content digest (the export
        # path). Both identify a workout or sample; the length says which regime produced it.
        if len(key) not in (16, 32):
            raise FieldError("key must be a 16-byte UUID or a 32-byte digest")
        return key

    def _ios_healthkit_readiness(self, conn, device: dict, body: dict) -> dict:
        """Import HealthKit bodyweight samples into the measurement log.

        HRV and RHR are no longer readiness inputs, so only bodyweight is accepted. The
        route name is kept for the installed client; a sample with any other field is
        refused rather than silently ignored.
        """
        self._ios_closed_fields(body, {"date", "samples"})
        day = body.get("date")
        if not isinstance(day, str):
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "date is required",
                fields={"date": "must be YYYY-MM-DD"},
            )
        try:
            datetime.date.fromisoformat(day)
        except ValueError as exc:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "date must be YYYY-MM-DD",
                fields={"date": "must be YYYY-MM-DD"},
            ) from exc
        samples = body.get("samples")
        if not isinstance(samples, list) or not 1 <= len(samples) <= 10:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "samples must contain one to ten observations",
                fields={"samples": "must contain one to ten observations"},
            )
        now = datetime.datetime.now(datetime.UTC)
        allowed = {
            "field", "value", "sample_id", "sample_at", "source_name",
            "source_bundle_id", "source_class", "source_model", "source_manufacturer",
        }
        recorded = 0
        for index, sample in enumerate(samples):
            if not isinstance(sample, dict):
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed", f"samples[{index}] must be an object",
                    fields={f"samples[{index}]": "must be an object"},
                )
            self._ios_closed_fields(sample, allowed)
            if sample.get("field") != "bodyweight_kg":
                raise ios_workflow.IOSWorkflowError(
                    400, "unknown_field", "only bodyweight_kg is accepted",
                    fields={f"samples[{index}].field": "must be bodyweight_kg"},
                )
            value = sample.get("value")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed", "value must be a positive number",
                    fields={f"samples[{index}].value": "must be a positive number"},
                )
            if not math.isfinite(float(value)):
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed", "value must be finite",
                    fields={f"samples[{index}].value": "must be finite"},
                )
            sample_id = sample.get("sample_id")
            if not isinstance(sample_id, str) or not 1 <= len(sample_id.strip()) <= 128:
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed", "sample_id must be a non-empty string",
                    fields={f"samples[{index}].sample_id": "must be 1-128 characters"},
                )
            raw_at = sample.get("sample_at")
            if not isinstance(raw_at, str):
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed", "sample_at must be ISO-8601",
                    fields={f"samples[{index}].sample_at": "must be ISO-8601"},
                )
            try:
                parsed_at = datetime.datetime.fromisoformat(raw_at)
            except ValueError as exc:
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed", "sample_at must be ISO-8601",
                    fields={f"samples[{index}].sample_at": "must be ISO-8601"},
                ) from exc
            if parsed_at.tzinfo is None:
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed", "sample_at must include an offset",
                    fields={f"samples[{index}].sample_at": "must include an offset"},
                )
            sample_at = parsed_at.astimezone(datetime.UTC)
            if sample_at > now + datetime.timedelta(minutes=5):
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed", "sample_at is in the future",
                    fields={f"samples[{index}].sample_at": "must not be in the future"},
                )
            if now - sample_at > datetime.timedelta(days=30):
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed", "bodyweight sample is older than 30 days",
                    fields={f"samples[{index}].sample_at": "must be within 30 days"},
                )
            source_name = sample.get("source_name")
            if source_name is not None and (
                not isinstance(source_name, str) or not 1 <= len(source_name.strip()) <= 128
            ):
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed", "source_name must be 1-128 characters",
                    fields={f"samples[{index}].source_name": "must be 1-128 characters"},
                )
            try:
                measurements_feature.record_once(
                    conn,
                    metric_key="bodyweight_kg",
                    value=float(value),
                    measured_on=sample_at.date().isoformat(),
                    method=source_name or None,
                    source="device",
                    external_id=sample_id,
                )
            except measurements_feature.MeasurementError as exc:
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed", str(exc),
                    fields={f"samples[{index}].value": str(exc)},
                ) from exc
            recorded += 1
        return {"recorded": recorded}

    IOS_SESSION_TYPES = (
        "auto", "squat", "hinge", "bench_squat", "bench_hinge", "accessory"
    )

    def _ios_request_settings(self, body: dict) -> dict[str, Any]:
        """Validate the optional workout settings; closed schema, server-owned defaults.

        The phone chooses an input (which session, whether a minimum session is acceptable);
        it never chooses a load, an exercise or a prescription. Omitted settings reproduce the
        Phase 2 behaviour exactly.
        """
        raw = body.get("settings")
        if raw is None:
            return plan_requests.default_settings()
        if not isinstance(raw, dict):
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "settings must be an object",
                fields={"settings": "must be an object"},
            )
        unknown = sorted(
            set(raw) - {
                "session_type", "minimum_session", "minimum_target_minutes",
                "top_set_intent", "technique_throttle",
            }
        )
        if unknown:
            raise ios_workflow.IOSWorkflowError(
                400, "unknown_field",
                "unknown setting(s): " + ", ".join(unknown),
                fields={key: "not accepted" for key in unknown},
            )
        session_type = raw.get("session_type", "auto")
        if not isinstance(session_type, str) or session_type not in self.IOS_SESSION_TYPES:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "session_type is not a known session type",
                fields={
                    "session_type": "must be one of "
                    + ", ".join(self.IOS_SESSION_TYPES)
                },
            )
        minimum = raw.get("minimum_session", False)
        if not isinstance(minimum, bool):
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "minimum_session must be true or false",
                fields={"minimum_session": "must be true or false"},
            )
        settings: dict[str, Any] = {
            "session_type": session_type, "minimum_session": minimum,
        }
        target = raw.get("minimum_target_minutes")
        if minimum and target not in (None, ""):
            allowed = minimum_session_mod.allowed_targets()
            message = (
                "must be one of " + minimum_session_mod.targets_text()
            )
            if isinstance(target, bool) or not isinstance(target, int) or target not in allowed:
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed",
                    "minimum_target_minutes " + message,
                    fields={"minimum_target_minutes": message},
                )
            settings["minimum_target_minutes"] = int(target)
        throttle = raw.get("technique_throttle")
        if throttle is not None:
            # MOD-TECH-001 is a per-session request, not stored state: it is frozen into the
            # plan at build time and never repeats on the next session. The phone offers the
            # main-work scope only, so no pattern list is accepted here.
            if not isinstance(throttle, bool):
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed",
                    "technique_throttle must be true or false",
                    fields={"technique_throttle": "must be true or false"},
                )
            settings["technique_throttle"] = throttle
        intent = raw.get("top_set_intent")
        if intent not in (None, ""):
            if not isinstance(intent, str) or intent not in (
                "off", "preferred", "required"
            ):
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed",
                    "top_set_intent must be off, preferred or required",
                    fields={
                        "top_set_intent": "must be off, preferred or required"
                    },
                )
            settings["top_set_intent"] = intent
        return settings

    def _ios_mint_watch(self, conn, device: dict, config: ios_config.IOSConfig) -> None:
        if device["kind"] != "phone":
            raise ios_workflow.IOSWorkflowError(
                403, "watch_mint_forbidden", "only a phone can mint a watch"
            )
        if not config.watch_enabled:
            raise ios_workflow.IOSWorkflowError(
                503, "watch_disabled", "watch device minting is disabled"
            )
        body = self._body()
        self._ios_closed_fields(body, {"label"})

        def mint(c, _device, payload):
            try:
                return ios_devices.mint_watch(
                    c,
                    parent_device_id=device["device_id"],
                    label=payload.get("label"),
                )
            except ValueError as exc:
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed", str(exc)
                ) from exc

        # Minting replaces (revokes) the active watch, so a lost 201 retried blindly would
        # revoke the credential it just delivered. With an Idempotency-Key the receipt replays
        # the original 201 instead. That receipt carries the plaintext watch token, so it gets
        # the short watch-mint retention rather than the standard 30-day window.
        self._ios_mutation(
            conn, device, "/api/ios/v1/devices/watch", body, config, mint,
            status=201, require_key=False,
            receipt_ttl_seconds=config.watch_mint_receipt_retention_seconds,
        )

    def _ios_delete(self) -> None:
        path = unquote(urlparse(self.path).path)
        parts = [part for part in path.split("/") if part]
        if len(parts) != 5 or parts[:4] != ["api", "ios", "v1", "devices"]:
            self._error(404, "not found")
            return
        target_id = parts[4]
        try:
            with db.Store(self.db_path) as store:
                device = self._ios_authenticate(store.connection)
                conn = store.connection
                target = conn.execute(
                    "SELECT device_id, kind, parent_device_id FROM ios_device "
                    "WHERE device_id = ?",
                    (target_id,),
                ).fetchone()
                if target is None:
                    self._error(404, "device not found")
                    return
                if device["kind"] == "watch" and target_id != device["device_id"]:
                    self._error(403, "forbidden")
                    return
                if device["kind"] == "phone":
                    allowed = (
                        target_id == device["device_id"]
                        or target["parent_device_id"] == device["device_id"]
                    )
                    if not allowed:
                        self._error(403, "forbidden")
                        return
                result = ios_devices.revoke_device(conn, target_id)
                self._json(200, result)
        except ios_devices.AuthError as exc:
            self._error(exc.status, exc.message, code=exc.code)
        except Exception as exc:
            self._unhandled(exc, f"iOS DELETE {path}")

    def _ios_illness(self, conn, device: dict, body: dict) -> dict:
        """Start or end an illness episode; the state is a server decision, not a client one."""
        self._ios_closed_fields(body, {"date", "action", "note"})
        day = str(body.get("date") or datetime.date.today().isoformat())
        action = str(body.get("action") or "")
        if action == "start":
            illness_feature.start(conn, day, note=body.get("note") or None)
        elif action == "end":
            illness_feature.end(conn, day, note=body.get("note") or None)
        else:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "action must be start or end",
                fields={"action": "must be start or end"},
            )
        return {"illness": illness_feature.state(conn, day)}

    @staticmethod
    def _ios_confirmations(body: dict) -> dict:
        """Validate the drop-confirmation map sent with a plan request.

        Only known confirmations are accepted and each must be an explicit boolean: an
        ambiguous value must not be read as consent to a training decision.
        """
        confirmations = body.get("confirmations") or {}
        if not isinstance(confirmations, dict):
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "confirmations must be an object",
                fields={"confirmations": "must be an object"},
            )
        unknown = sorted(set(confirmations) - {"drop"})
        if unknown:
            raise ios_workflow.IOSWorkflowError(
                400, "unknown_field",
                "unknown confirmation(s): " + ", ".join(unknown),
                fields={key: "not accepted" for key in unknown},
            )
        for key, value in confirmations.items():
            if not isinstance(value, bool):
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed", f"{key} must be true or false",
                    fields={key: "must be true or false"},
                )
        return confirmations

    @staticmethod
    def _ios_illness_decision(conn, body: dict, today: str):
        """Load the illness state and require one explicit choice while an episode is active.

        Recovery and acknowledgement are the athlete's decision; the server never chooses
        either on their behalf.
        """
        illness_state = illness_feature.state(conn, today)
        recovery = body.get("illness_recovery", False)
        illness_ack = body.get("illness_ack", False)
        for key, value in (("illness_recovery", recovery), ("illness_ack", illness_ack)):
            if not isinstance(value, bool):
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed", f"{key} must be true or false",
                    fields={key: "must be true or false"},
                )
        if illness_state["active"] and not (recovery or illness_ack):
            raise ios_workflow.IOSWorkflowError(
                409, "illness_decision_required",
                "an illness episode is active; choose a recovery session or confirm training",
                details={
                    "illness": illness_state,
                    "can_recover": True,
                    "can_train": True,
                },
            )
        return illness_state, recovery, illness_ack

    @staticmethod
    def _ios_scheduled_decision(decision_request):
        """Validate the optional scheduled-deload decision before it can be recorded.

        The decision is checked field by field here so a malformed request fails with a 400
        before any state is mutated.
        """
        if decision_request is not None:
            if not isinstance(decision_request, dict):
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed",
                    "scheduled_deload_decision must be an object",
                    fields={"scheduled_deload_decision": "must be an object"},
                )
            unknown_decision_fields = sorted(
                set(decision_request) - {
                    "event_id", "decision", "expected_decision_id",
                }
            )
            if unknown_decision_fields:
                raise ios_workflow.IOSWorkflowError(
                    400, "unknown_field",
                    "unknown scheduled-deload decision field(s): "
                    + ", ".join(unknown_decision_fields),
                    fields={key: "not accepted" for key in unknown_decision_fields},
                )
            required_decision_fields = {
                "event_id", "decision", "expected_decision_id",
            }
            missing_decision_fields = sorted(
                required_decision_fields - set(decision_request)
            )
            if missing_decision_fields:
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed",
                    "scheduled-deload decision is missing required fields",
                    fields={key: "required" for key in missing_decision_fields},
                )
            if not isinstance(decision_request.get("event_id"), str) \
                    or not decision_request["event_id"].strip():
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed", "event_id must be a non-empty string",
                    fields={"event_id": "must be a non-empty string"},
                )
            if not isinstance(decision_request.get("decision"), str) \
                    or decision_request["decision"] not in {
                        "accept", "defer", "dismiss",
                    }:
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed",
                    "decision must be accept, defer, or dismiss",
                    fields={"decision": "must be accept, defer, or dismiss"},
                )
            expected_id = decision_request.get("expected_decision_id")
            if expected_id is not None and (
                isinstance(expected_id, bool) or not isinstance(expected_id, int)
            ):
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed",
                    "expected_decision_id must be an integer or null",
                    fields={"expected_decision_id": "must be an integer or null"},
                )
        return decision_request

    def _ios_prescription(self, conn, device: dict, body: dict) -> dict:
        """Queue one plan request for background construction and return 202.

        The handler validates the request shape, then delegates to the shared
        ``plan_requests.queue_plan_request`` path — the same one daily pre-generation
        uses — which resolves the illness and scheduled-deload gates and freezes the
        build inputs before enqueueing. It never builds inline: the worker builds from
        the persisted request, and the phone polls ``/plans/current`` for the result.
        A POST is always a request for a new plan; it never returns a cached or
        pre-generated plan instead.
        """
        config = self._ios_require_mutations()

        self._ios_closed_fields(
            body, {
                "confirmations", "scheduled_deload_decision",
                "settings", "illness_recovery", "illness_ack",
            }
        )
        settings = self._ios_request_settings(body)
        # The plan belongs to the pairing: a phone is its own pairing; a watch uses the phone
        # that minted it. Any non-revoked device in the pairing may start it.
        pairing = ios_workflow.pairing_device_id(conn, device["device_id"])
        confirmations = self._ios_confirmations(body)

        # Plan dates are Europe/London dates, matching the 02:00 pre-generation and the
        # 22:00 expiry floor, not whatever timezone the host happens to run in.
        today = plan_validity.london_today().isoformat()

        illness_state, recovery, illness_ack = self._ios_illness_decision(
            conn, body, today
        )
        decision_request = self._ios_scheduled_decision(
            body.get("scheduled_deload_decision")
        )
        operation_id = getattr(self, "_ios_operation_id", None)
        queued = plan_requests.queue_plan_request(
            conn,
            device_id=device["device_id"],
            pairing_device_id=pairing,
            config=config,
            today=today,
            settings=settings,
            confirmations=confirmations,
            illness_state=illness_state,
            recovery=recovery,
            illness_ack=illness_ack,
            decision_request=decision_request,
            operation_id=operation_id,
            origin="requested",
        )
        # The queue is the table; this only tells the dispatcher there is something to look at.
        ios_plan_worker.start_dispatcher(self.db_path, _CPU_JOB_SLOTS)
        return {**queued, "retry_after_ms": self._ios_retry_after("queued")}

    @staticmethod
    def _ios_retry_after(status: str) -> int:
        """Poll guidance: the client's own schedule is the contract, this only seeds it."""
        if status == "queued":
            return 1000
        if status == "building":
            return 2000
        return 0

    def _ios_assert_executable(self, conn, plan: dict, row) -> None:
        """Refuse a plan a constraint recorded *after* it was issued now forbids (DEC-STATE-04).

        This is the stale-plan guard, not the primary refusal: a veto the engine already knew
        about fails the build with `constraint_veto` and is never published (`ios_plan_worker`).
        What remains is drift — an injury recorded between build and start — and frozen history
        must not be silently rebuilt, so the plan keeps its identity and the start is refused.
        Re-evaluation uses the plan's own `for_date`, so a constraint that began later cannot
        retro-invalidate an earlier plan.
        """
        from strength_coach.prescribe import constraints as constraints_mod

        issues = [str(issue) for issue in plan.get("issues") or []]
        blockers = [issue for issue in issues if issue.startswith("CONSTRAINT_VETO:")]
        exercise_ids = [
            str(item["exercise_id"])
            for item in plan.get("items") or []
            if isinstance(item, dict) and item.get("exercise_id")
        ]
        vetoes = constraints_mod.start_vetoes(
            conn, exercise_ids, for_date=str(row["for_date"])
        )
        blockers.extend(
            f"CONSTRAINT_VETO:{exercise_id}:{reason}"
            for exercise_id, reason in vetoes
        )
        unique = list(dict.fromkeys(blockers))
        if not unique:
            return
        raise ios_workflow.IOSWorkflowError(
            409, "plan_not_executable",
            "a constraint recorded since this plan was issued forbids part of it",
            details={
                "issues": unique,
                "exercise_ids": [issue.split(":", 2)[1] for issue in unique],
            },
        )

    def _ios_bind_execution_id(self, conn, row, body: dict) -> str:
        """The execution this start becomes: the plan's own id (D1).

        A legacy row issued before the column existed mints one now, so an old plan still binds
        to a stable id instead of starting under an id no device can name.
        """
        execution_id = str(row["execution_id"] or "")
        supplied = body.get("execution_id")
        if supplied is not None:
            if not isinstance(supplied, str) or not supplied.strip():
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed",
                    "execution_id must be a non-empty string",
                    fields={"execution_id": "must be a non-empty string"},
                )
            if execution_id and supplied.strip() != execution_id:
                raise ios_workflow.IOSWorkflowError(
                    409, "execution_id_mismatch",
                    "this start names a different execution than the plan",
                    details={"execution_id": execution_id},
                )
        if not execution_id:
            # Backward compatibility is gone: a plan issued before execution identity existed
            # cannot be bound, and every such plan is past its four-hour window anyway.
            raise ios_workflow.IOSWorkflowError(
                409, "plan_not_bindable",
                "this plan predates execution identity; request a new one",
                details={"issued_plan_id": row["issued_plan_id"]},
            )
        return execution_id

    def _ios_check_bind_window(self, row, started_at_raw) -> str:
        """Bind by the athlete's recorded start, not by the sync (D13).

        A session started at 23:50 and synced at 00:10 is the session that happened. The plan's
        own issue window decides: the recorded start must fall inside it, and the plan's date
        must still be today or yesterday. One minute of tolerance absorbs a client clock offset
        that the server clock derivation has already bounded.
        """
        if started_at_raw is not None and not isinstance(started_at_raw, str):
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed",
                "started_at must be an ISO-8601 string",
                fields={"started_at": "must be an ISO-8601 string"},
            )
        try:
            created_at = _parse_iso_utc(row["created_at"])
            closes_at = _parse_iso_utc(row["plan_expires_at"] or row["request_expires_at"])
            started_at = (
                _parse_iso_utc(started_at_raw) if started_at_raw
                else _parse_iso_utc(ios_workflow.now_iso())
            )
        except ValueError as exc:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", str(exc)
            ) from exc
        # Plan dates are Europe/London dates; a late-evening plan may still be startable
        # past midnight inside its one-hour floor, which is yesterday's for_date.
        today = plan_validity.london_today()
        allowed_dates = {
            today.isoformat(), (today - datetime.timedelta(days=1)).isoformat(),
        }
        if str(row["for_date"]) not in allowed_dates:
            raise ios_workflow.IOSWorkflowError(
                410, "plan_expired", "issued plan was for an earlier server date"
            )
        if (
            started_at < created_at - datetime.timedelta(seconds=60)
            or started_at > closes_at
        ):
            raise ios_workflow.IOSWorkflowError(
                410, "plan_expired",
                "the recorded start is outside the plan's start window",
                details={
                    "created_at": row["created_at"],
                    "closes_at": row["plan_expires_at"] or row["request_expires_at"],
                },
            )
        return started_at.isoformat()

    def _ios_plan_payload(self, conn, device: dict) -> dict:
        """The authoritative plan-request state for this device (contract §4.2, §6).

        `none` is a normal answer, not a 404: no live request, or a request that expired
        before it could be built or started. Expired rows are not deleted; they are simply no
        longer live.
        """
        # Reap a stuck queued/building request even when the dispatcher is blocked; the read
        # still answers `none` for an expired row, and the sweep keeps its stored state honest.
        ios_workflow.terminalise_stale(conn, ios_workflow.now_iso())
        pairing = ios_workflow.pairing_device_id(conn, device["device_id"])
        row = ios_workflow.current_plan(conn, pairing)
        if row is None:
            return {"status": "none"}
        if str(row["status"]) in {"queued", "building", "ready"} and \
                plan_validity.supersede_if_invalid(
                    conn, row,
                    # A queued legacy row (no fingerprint) still builds from current
                    # inputs and is stamped at publish; a ready one cannot prove its
                    # inputs and is superseded here.
                    allow_missing=str(row["status"]) != "ready",
                ):
            # A plan-affecting settings/config/generator change invalidated this plan.
            # It is superseded, never deleted and never regenerated here: `none` sends
            # the app back to its ordinary request flow.
            return {"status": "none"}
        status = str(row["status"])
        now = ios_workflow.now_iso()
        if status in {"queued", "building"}:
            if str(row["request_expires_at"]) <= now:
                return {"status": "none"}
        elif status == "ready":
            if row["plan_expires_at"] is not None and str(row["plan_expires_at"]) <= now:
                return {"status": "none"}
        elif status == "skipped":
            return {"status": "none"}
        payload: dict[str, Any] = {
            "issued_plan_id": row["issued_plan_id"],
            "execution_id": row["execution_id"],
            "status": status,
            "for_date": row["for_date"],
            "elapsed_seconds": _elapsed_seconds(row["created_at"], now),
            "request_expires_at": row["request_expires_at"],
            "plan_expires_at": row["plan_expires_at"],
            "retry_after_ms": self._ios_retry_after(status),
            "settings": ios_workflow.load_settings(row),
            "plan": None,
            "load_catalogue": None,
            "warnings": [],
            "error": None,
        }
        if status == "ready":
            plan = json.loads(row["plan_json"])
            payload.update({
                "session_type": row["session_type"],
                "plan": plan,
                # The shipped substitution loads (D9). Null for a plan built before the
                # catalogue existed, which the phone treats as "no base available".
                "load_catalogue": (
                    json.loads(row["load_catalogue_json"])
                    if row["load_catalogue_json"] else None
                ),
                "warnings": list(plan.get("warnings") or []),
            })
        elif status == "error":
            error = dict(self._ios_failure_details(row))
            error.update({
                "code": row["error_code"] or "build_failed",
                "message": row["error_message"] or "the plan could not be built",
            })
            payload["error"] = error
        return payload

    @staticmethod
    def _ios_failure_details(row) -> dict[str, Any]:
        """The structured recovery facts persisted with a failed request, if any.

        A malformed value is ignored rather than turning a plan-state read into a 500; the
        code and message remain the contract, and details are additive.
        """
        raw = row["error_details_json"]
        if not raw:
            return {}
        try:
            details = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return details if isinstance(details, dict) else {}

    def _ios_start(self, conn, device: dict, body: dict) -> dict:
        """Start the workout bound to an issued plan for either device in the pairing.

        The plan's execution identity is bound here; a completed plan is never reopened, and a
        different execution id is a conflict. Identity and state decide a start, never elapsed time.
        With a validated X-Preserved-Pairing header naming the plan's old pairing, the plan stays
        startable after a credential wipe even though that pairing was revoked (its plan is
        superseded by the revocation): a plan retired only by revocation remains eligible, while
        an expired plan or one superseded by a newer request keeps its existing error.
        """
        # Either device of the pairing may start (S5); the watch's execution writes are the
        # read-only surface, not the start.
        self._ios_closed_fields(body, {"issued_plan_id", "execution_id", "started_at"})
        issued_plan_id = body.get("issued_plan_id")
        if not isinstance(issued_plan_id, str) or not issued_plan_id.strip():
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "issued_plan_id is required",
                fields={"issued_plan_id": "required"},
            )
        row = ios_workflow.get_plan(conn, issued_plan_id.strip(), device["device_id"])
        if row is None:
            raise ios_workflow.IOSWorkflowError(
                404, "plan_not_found", "issued plan not found"
            )
        preserved_pairing, caller_pairing = self._ios_preserved_context()
        preserved_plan = (
            preserved_pairing is not None
            and row["pairing_device_id"] == preserved_pairing
        )
        if row["pairing_device_id"] != caller_pairing and not preserved_plan:
            raise ios_workflow.IOSWorkflowError(
                404, "plan_not_found", "issued plan not found"
            )
        plan_status = str(row["status"])
        if plan_status in {"queued", "building"}:
            if preserved_plan and row["superseded_at"] is not None:
                # A revoked queued plan was never built and will never be selected again;
                # answer with the terminal error instead of inviting an endless poll.
                raise ios_workflow.IOSWorkflowError(
                    410, "plan_superseded", "a newer issued plan replaced this one"
                )
            raise ios_workflow.IOSWorkflowError(
                409, "plan_not_ready", "the plan is still being generated",
                details={
                    "status": plan_status,
                    "retry_after_ms": self._ios_retry_after(plan_status),
                },
            )
        if plan_status == "error":
            raise ios_workflow.IOSWorkflowError(
                410, "plan_failed", "the plan could not be generated",
                details={
                    **self._ios_failure_details(row),
                    "code": row["error_code"],
                    "message": row["error_message"],
                },
            )
        if plan_status == "skipped":
            # Never built: superseded by a newer request, or past its build deadline.
            raise ios_workflow.IOSWorkflowError(
                410,
                "plan_superseded" if row["error_code"] == "superseded" else "plan_expired",
                "this plan is no longer available",
                details={"code": row["error_code"]},
            )
        if row["superseded_at"] is not None and not (
            preserved_plan
            and ios_workflow.superseded_only_by_revocation(conn, row)
        ):
            raise ios_workflow.IOSWorkflowError(
                410, "plan_superseded", "a newer issued plan replaced this one"
            )
        if row["consumed_at"] is not None:
            existing = (
                workout.get(conn, row["workout_id"]) if row["workout_id"] else None
            )
            requested_execution = body.get("execution_id")
            # A replayed offline start must acknowledge the execution it already owns even
            # after another device completed it. The late-reconciliation window, not a
            # reopened session, is what accepts the watch's queued sets afterwards.
            if existing is not None and (
                existing["status"] == "in_progress"
                or (
                    isinstance(requested_execution, str)
                    and requested_execution == existing["workout_id"]
                )
            ):
                return existing
            raise ios_workflow.IOSWorkflowError(
                410, "plan_consumed", "issued plan has already been used",
                details={
                    "workout_id": row["workout_id"],
                    "status": existing["status"] if existing else None,
                },
            )
        # Validity fingerprint: a live start of a plan whose settings/config/generator
        # inputs changed since issue is refused as superseded (and the row is superseded,
        # never deleted). Two starts are exempt because the work is already captured:
        # preserved replay after a credential wipe, and an offline start recorded well
        # before this sync. Orphaning captured training over a later settings change
        # would lose sets; the offline-conflict policy is Phase 2 (strength-app#5).
        captured_offline = False
        if body.get("started_at"):
            try:
                captured_offline = _parse_iso_utc(body["started_at"]) < (
                    ios_workflow.now() - datetime.timedelta(minutes=5)
                )
            except ValueError:
                captured_offline = False
        if not preserved_plan and not captured_offline and \
                plan_validity.supersede_if_invalid(conn, row):
            raise ios_workflow.IOSWorkflowError(
                410, "plan_superseded",
                "settings changed since this plan was issued; request a new one",
                details={"reason": "plan_invalidated"},
            )
        execution_id = self._ios_bind_execution_id(conn, row, body)
        recorded_start = self._ios_check_bind_window(row, body.get("started_at"))
        self._ios_idle_sweep(conn)
        plan = json.loads(row["plan_json"])
        self._ios_assert_executable(conn, plan, row)
        try:
            with db.transaction(conn):
                prescription_id = row["prescription_id"]
                # A Phase 2 row already carries its prescription. Writing another here would
                # duplicate append-only history; only a post-R7 preview persists at start.
                written_prescription = None
                if prescription_id is None:
                    written_prescription = prescription_persistence.store_plan(conn, plan)
                    prescription_id = written_prescription
                result = workout.start(
                    conn,
                    for_date=row["for_date"],
                    plan=plan,
                    session_type=row["session_type"],
                    prescription_id=prescription_id,
                    owner_device_id=device["device_id"],
                    # The plan names the execution, so an offline start and its later sync are the
                    # same workout. Identity and state decide that, never elapsed time: an
                    # execution id that already has a session returns it, and a different
                    # execution may coexist with an open one (D1, WP5).
                    workout_id=execution_id,
                    allow_concurrent=True,
                    # The athlete's recorded start, not the sync time: a session started at
                    # 23:50 and sent at 00:10 keeps its real start and its real date. When the
                    # client sent nothing, the model keeps its own clock so the stored value
                    # has the same shape it always had.
                    started_at=recorded_start if body.get("started_at") else None,
                )
                consumed = ios_workflow.consume_plan(
                    conn, issued_plan_id, result["workout_id"],
                    ios_workflow.now_iso(),
                    prescription_id=written_prescription,
                    # Only a revocation-superseded plan reaches here; the exact timestamp
                    # guard keeps ordinary starts and concurrent supersessions strict.
                    allow_superseded_at=row["superseded_at"],
                )
                if consumed != 1:
                    raise ios_workflow.IOSWorkflowError(
                        410, "plan_consumed", "issued plan has already been used"
                    )
                return result
        except ValueError as exc:
            if "already in progress" in str(exc):
                current = workout.active_workout(conn)
                raise ios_workflow.IOSWorkflowError(
                    409, "workout_active", str(exc),
                    details={
                        "workout_id": current["workout_id"] if current else None
                    },
                ) from exc
            raise

    # --- manual recovery (strength-app#6) ------------------------------------
    #
    # The athlete trained from a plan the server refused to start (expired,
    # superseded/invalidated, consumed by another workout, not executable, not
    # bindable, or the plan row is gone). Recovery records that performed work as a
    # real completed session under a fresh workout_id; the original plan row is
    # never consumed, bound or mutated. It counts as training everywhere except
    # adherence, which makes no claim against a prescription that was never started.

    MANUAL_RECOVERY_REFUSALS = frozenset({
        "plan_expired", "plan_superseded", "plan_not_found",
        "plan_not_executable", "plan_not_bindable", "plan_consumed",
    })
    MANUAL_RECOVERY_MAX_SETS = 200
    MANUAL_RECOVERY_MAX_FORM_RATINGS = 200
    MANUAL_RECOVERY_MAX_EXECUTION_EVENTS = 2000
    MANUAL_RECOVERY_MAX_EXECUTION_CHANGES = 500
    MANUAL_RECOVERY_WINDOW_DAYS = 28

    @staticmethod
    def _ios_recovery_error(status: int, code: str, message: str, **kwargs):
        return ios_workflow.IOSWorkflowError(status, code, message, **kwargs)

    def _ios_recovery_list(self, body: dict, field: str, cap: int) -> list:
        raw = body.get(field)
        if raw is None:
            return []
        if not isinstance(raw, list):
            raise self._ios_recovery_error(
                400, "validation_failed", f"{field} must be a list",
                fields={field: "must be a list"},
            )
        if len(raw) > cap:
            raise self._ios_recovery_error(
                400, "validation_failed", f"at most {cap} {field} per recovery",
                fields={field: f"at most {cap}"},
            )
        return raw

    @staticmethod
    def _ios_recovery_operation_id(raw, field: str) -> str | None:
        if raw is None:
            return None
        if not isinstance(raw, str) or not raw.strip() or len(raw.strip()) > 64:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed",
                f"{field} must be a non-empty string",
                fields={field: "must be a non-empty string"},
            )
        return raw.strip()

    def _ios_recovery_sets(self, conn, raw_sets: list) -> list[dict]:
        """Validate recovered sets; plan attribution is audit-only and stripped."""
        preserved_pairing, caller_pairing = self._ios_preserved_context()
        pairings = {pairing for pairing in (caller_pairing, preserved_pairing)
                    if pairing}
        entities = exercises.taxonomy().entities
        validated: list[dict] = []
        seen_identities: set[tuple[str, int]] = set()
        for index, raw in enumerate(raw_sets):
            if not isinstance(raw, dict):
                raise self._ios_recovery_error(
                    400, "validation_failed", f"sets[{index}] must be an object",
                    fields={f"sets[{index}]": "must be an object"},
                )
            self._ios_closed_fields(raw, {
                "exercise_id", "load_kg", "reps", "rir", "velocity_mps",
                "set_index", "performed_at", "origin_device_id",
                "source_operation_id", "rep_velocities",
                "plan_item_index", "substitutes_plan_item_index",
            })
            payload = self._ios_set_payload(
                conn, "", raw, recovery_pairings=pairings,
            )
            if payload["exercise_id"] not in entities:
                raise self._ios_recovery_error(
                    400, "validation_failed",
                    f"unknown exercise: {payload['exercise_id']}",
                    fields={f"sets[{index}].exercise_id": "unknown exercise"},
                )
            if payload["set_index"] is None:
                raise self._ios_recovery_error(
                    400, "validation_failed", "set_index is required",
                    fields={f"sets[{index}].set_index": "required"},
                )
            identity = (payload["exercise_id"], int(payload["set_index"]))
            if identity in seen_identities:
                raise self._ios_recovery_error(
                    400, "validation_failed",
                    "duplicate set identity in recovery payload",
                    fields={f"sets[{index}].set_index": "duplicate set identity"},
                )
            seen_identities.add(identity)
            if payload["performed_at"] is not None:
                try:
                    _parse_iso_utc(payload["performed_at"])
                except ValueError as exc:
                    raise self._ios_recovery_error(
                        400, "validation_failed", str(exc),
                        fields={f"sets[{index}].performed_at": "must be ISO-8601"},
                    ) from exc
            validated.append({
                **payload,
                "source_operation_id": self._ios_recovery_operation_id(
                    raw.get("source_operation_id"),
                    f"sets[{index}].source_operation_id",
                ),
            })
        return validated

    def _ios_recovery_forms(self, conn, raw_forms: list) -> list[dict]:
        entities = exercises.taxonomy().entities
        validated: list[dict] = []
        for index, raw in enumerate(raw_forms):
            if not isinstance(raw, dict):
                raise self._ios_recovery_error(
                    400, "validation_failed",
                    f"form_ratings[{index}] must be an object",
                    fields={f"form_ratings[{index}]": "must be an object"},
                )
            self._ios_closed_fields(raw, {
                "exercise_id", "rating", "note", "origin_device_id",
                "source_operation_id",
            })
            exercise_id = raw.get("exercise_id")
            if not isinstance(exercise_id, str) or not exercise_id.strip():
                raise self._ios_recovery_error(
                    400, "validation_failed", "exercise_id is required",
                    fields={f"form_ratings[{index}].exercise_id": "required"},
                )
            exercise_id = exercise_id.strip()
            if exercise_id not in entities:
                raise self._ios_recovery_error(
                    400, "validation_failed",
                    f"unknown exercise: {exercise_id}",
                    fields={f"form_ratings[{index}].exercise_id": "unknown exercise"},
                )
            try:
                rating = _integer(raw.get("rating"))
            except (TypeError, ValueError) as exc:
                raise self._ios_recovery_error(
                    400, "validation_failed", "rating must be an integer",
                    fields={f"form_ratings[{index}].rating": "must be an integer"},
                ) from exc
            if rating is None or not 1 <= rating <= 5:
                raise self._ios_recovery_error(
                    400, "validation_failed", "rating must be 1-5",
                    fields={f"form_ratings[{index}].rating": "must be 1-5"},
                )
            note = raw.get("note")
            if note is not None and not isinstance(note, str):
                raise self._ios_recovery_error(
                    400, "validation_failed", "note must be a string",
                    fields={f"form_ratings[{index}].note": "must be a string"},
                )
            origin_device_id = raw.get("origin_device_id")
            if origin_device_id is not None:
                if not isinstance(origin_device_id, str) \
                        or not origin_device_id.strip():
                    raise self._ios_recovery_error(
                        400, "validation_failed",
                        "origin_device_id must be a non-empty string",
                        fields={
                            f"form_ratings[{index}].origin_device_id":
                                "must be a non-empty string",
                        },
                    )
                origin_device_id = origin_device_id.strip()
                self._ios_recovery_origin(conn, origin_device_id)
            validated.append({
                "exercise_id": exercise_id,
                "rating": rating,
                "note": note or None,
                "origin_device_id": origin_device_id,
                "source_operation_id": self._ios_recovery_operation_id(
                    raw.get("source_operation_id"),
                    f"form_ratings[{index}].source_operation_id",
                ),
            })
        return validated

    def _ios_recovery_veto_issues(self, conn, row) -> list[str]:
        """Constraint-veto issues for the refused plan, recomputed read-only."""
        try:
            plan = json.loads(row["plan_json"]) if row["plan_json"] else {}
        except (TypeError, ValueError):
            plan = {}
        if not isinstance(plan, dict):
            plan = {}
        issues = [str(issue) for issue in plan.get("issues") or []]
        blockers = [issue for issue in issues
                    if issue.startswith("CONSTRAINT_VETO:")]
        exercise_ids = [
            str(item["exercise_id"])
            for item in plan.get("items") or []
            if isinstance(item, dict) and item.get("exercise_id")
        ]
        from strength_coach.prescribe import constraints as constraints_mod

        vetoes = constraints_mod.start_vetoes(
            conn, exercise_ids, for_date=str(row["for_date"])
        )
        blockers.extend(
            f"CONSTRAINT_VETO:{exercise_id}:{reason}"
            for exercise_id, reason in vetoes
        )
        return list(dict.fromkeys(blockers))

    def _ios_recovery_eligibility(self, conn, row, *, preserved_plan: bool,
                                  started_at: datetime.datetime,
                                  refusal_code: str,
                                  execution_id: str) -> tuple[list[str], list[str]]:
        """Server-recomputed eligibility for a found plan row of this pairing.

        Returns (server_reasons, constraint_veto_issues); a non-empty reasons list
        means eligible. Raises the terminal refusals: plan_failed, plan_not_ready
        and plan_still_startable. The claimed refusal_code is audit, not authority:
        several reasons can co-occur (expired and superseded), so eligibility is
        any server-verified refusal, never an exact string match. The plan row is
        only read — fingerprint comparison here never supersedes it.
        """
        status = str(row["status"])
        if status == "error":
            raise self._ios_recovery_error(
                410, "plan_failed", "the plan could not be generated",
                details={
                    **self._ios_failure_details(row),
                    "code": row["error_code"],
                    "message": row["error_message"],
                },
            )
        if row["consumed_at"] is not None:
            if row["workout_id"] and str(row["workout_id"]) == execution_id:
                raise self._ios_recovery_error(
                    409, "manual_recovery_already_recorded",
                    "this execution already landed as a workout",
                    details={"workout_id": row["workout_id"]},
                )
            return ["plan_consumed"], []
        if status == "skipped":
            reason = ("plan_superseded" if row["error_code"] == "superseded"
                      else "plan_expired")
            return [reason], []
        if status in {"queued", "building"}:
            if row["superseded_at"] is not None:
                # A superseded request will never publish (guarded publish), so it
                # is terminal even though its status never left queued/building.
                return ["plan_superseded"], []
            raise self._ios_recovery_error(
                409, "plan_not_ready", "the plan is still being generated",
                details={
                    "status": status,
                    "retry_after_ms": self._ios_retry_after(status),
                },
            )
        reasons: list[str] = []
        if row["superseded_at"] is not None and not (
            preserved_plan
            and ios_workflow.superseded_only_by_revocation(conn, row)
        ):
            reasons.append("plan_superseded")
        if not row["execution_id"]:
            reasons.append("plan_not_bindable")
        # Expired bind window/date, judged by the recorded start exactly as the
        # start route judges it: for_date today/yesterday (Europe/London) and the
        # start inside [created_at - 60s, closes_at].
        try:
            created_at = _parse_iso_utc(row["created_at"])
            closes_at = _parse_iso_utc(
                row["plan_expires_at"] or row["request_expires_at"]
            )
        except ValueError:
            created_at = closes_at = None
        today = plan_validity.london_today()
        allowed_dates = {
            today.isoformat(), (today - datetime.timedelta(days=1)).isoformat(),
        }
        if str(row["for_date"]) not in allowed_dates or created_at is None \
                or closes_at is None \
                or started_at < created_at - datetime.timedelta(seconds=60) \
                or started_at > closes_at:
            reasons.append("plan_expired")
        veto_issues: list[str] = []
        if not reasons and not preserved_plan:
            # Invalidated: read-only fingerprint compare. Preserved replay is
            # exempt from invalidation on the start route, so a preserved plan
            # that would still start is still startable, not recoverable. A
            # fingerprint that cannot be computed cannot prove validity; the
            # performed work is not lost over a config-read failure.
            try:
                valid = plan_validity.row_is_valid(conn, row)
            except Exception:
                valid = False
            if not valid:
                reasons.append("plan_superseded")
        if not reasons or refusal_code == "plan_not_executable":
            # The veto is recomputed for eligibility and audit. It is never a
            # blocker on recovery itself: when the refusal was not_executable the
            # work already happened under that constraint.
            from strength_coach.prescribe import constraints as constraints_mod

            try:
                veto_issues = self._ios_recovery_veto_issues(conn, row)
            except constraints_mod.ConstraintCheckUnavailable as exc:
                # Already eligible for another reason: here the veto is audit only, and
                # performed work is not held back for it. Otherwise it decides, so the
                # phone retries.
                if not reasons:
                    raise
                print(f"recovery veto audit skipped: {exc}", file=sys.stderr, flush=True)
            if veto_issues and "plan_not_executable" not in reasons:
                reasons.append("plan_not_executable")
        if not reasons:
            raise self._ios_recovery_error(
                409, "plan_still_startable",
                "this plan can still be started normally",
                details={"issued_plan_id": row["issued_plan_id"]},
            )
        return reasons, veto_issues

    def _ios_recovery_response(self, conn, workout_id: str, *,
                               already_recovered: bool) -> dict:
        """Workout detail plus the manual-recovery provenance block."""
        data = workout.get(conn, workout_id)
        if data is None:
            raise self._ios_recovery_error(
                404, "workout_not_found", "workout not found"
            )
        audit: dict[str, Any] = {}
        event = conn.execute(
            "SELECT payload_json FROM workout_event WHERE workout_id = ? "
            "AND event_type = 'manual_recovery' ORDER BY event_id DESC LIMIT 1",
            (workout_id,),
        ).fetchone()
        if event is not None:
            try:
                parsed = json.loads(event["payload_json"] or "{}")
            except (TypeError, ValueError):
                parsed = {}
            if isinstance(parsed, dict):
                audit = parsed
        data["provenance"] = "manual_recovery"
        data["recovered_from"] = {
            "issued_plan_id": data.get("recovered_from_issued_plan_id"),
            "execution_id": data.get("recovered_execution_id"),
            "refusal_code": audit.get("refusal_code"),
            "plan_row_found": bool(audit.get("plan_row_found")),
        }
        data["already_recovered"] = already_recovered
        data["adherence"] = adherence.unavailable("manual_recovery")
        return data

    def _ios_manual_recovery(self, conn, device: dict, body: dict) -> tuple[int, dict]:
        """Recover a performed session whose issued plan was refused at start.

        Phone-only (enforced at dispatch), preserved-pairing header honoured, and
        the whole creation runs inside the `_ios_mutation` transaction: insert the
        in-progress shell, add every set, form ratings, finish (materialise, dwell,
        analytics, reconciliation window), then execution events and the audit
        event. Any failure rolls the whole recovery back. Zero sets is a valid
        recovery — the session is never lost for being empty.
        """
        self._ios_closed_fields(body, {
            "issued_plan_id", "execution_id", "refusal_code", "started_at",
            "ended_at", "session_type", "for_date", "duration_min",
            "session_rpe", "not_recorded", "notes", "productivity",
            "pending_devices", "source_operation_ids", "sets", "form_ratings",
            "execution_events", "execution_changes",
        })
        issued_plan_id = body.get("issued_plan_id")
        execution_id = body.get("execution_id")
        refusal_code = body.get("refusal_code")
        for field, value in (("issued_plan_id", issued_plan_id),
                             ("execution_id", execution_id)):
            if not isinstance(value, str) or not value.strip():
                raise self._ios_recovery_error(
                    400, "validation_failed", f"{field} is required",
                    fields={field: "required"},
                )
        assert isinstance(issued_plan_id, str) and isinstance(execution_id, str)
        issued_plan_id = issued_plan_id.strip()
        execution_id = execution_id.strip()
        if refusal_code not in self.MANUAL_RECOVERY_REFUSALS:
            raise self._ios_recovery_error(
                400, "validation_failed", "refusal_code is not a refusal class",
                fields={"refusal_code": "must be a refusal class"},
            )
        payload_hash = ios_workflow.request_hash(body)

        # Duplicate first: an existing recovery for this execution decides before
        # any other validation, so a retry after the 28-day window still resolves.
        existing_recovery = conn.execute(
            "SELECT workout_id, recovery_payload_hash FROM workout_session "
            "WHERE recovered_execution_id = ?",
            (execution_id,),
        ).fetchone()
        if existing_recovery is not None:
            if existing_recovery["recovery_payload_hash"] != payload_hash:
                raise self._ios_recovery_error(
                    409, "manual_recovery_conflict",
                    "this execution was already recovered with different content",
                    details={"workout_id": existing_recovery["workout_id"]},
                )
            return 200, self._ios_recovery_response(
                conn, str(existing_recovery["workout_id"]),
                already_recovered=True,
            )
        landed = conn.execute(
            "SELECT workout_id FROM workout_session WHERE workout_id = ?",
            (execution_id,),
        ).fetchone()
        if landed is not None:
            raise self._ios_recovery_error(
                409, "manual_recovery_already_recorded",
                "this execution already landed as a workout",
                details={"workout_id": execution_id},
            )

        # Bounds and completion fields, mirroring the complete route.
        now = ios_workflow.now()
        started_raw, ended_raw = body.get("started_at"), body.get("ended_at")
        for field, value in (("started_at", started_raw),
                             ("ended_at", ended_raw)):
            if not isinstance(value, str) or not value.strip():
                raise self._ios_recovery_error(
                    400, "validation_failed", f"{field} is required",
                    fields={field: "required"},
                )
        assert isinstance(started_raw, str) and isinstance(ended_raw, str)
        try:
            started_at = _parse_iso_utc(started_raw)
            ended_at = _parse_iso_utc(ended_raw)
        except ValueError as exc:
            raise self._ios_recovery_error(
                400, "validation_failed", str(exc),
                fields={"started_at": "must be ISO-8601"},
            ) from exc
        if started_at < now - datetime.timedelta(
            days=self.MANUAL_RECOVERY_WINDOW_DAYS
        ):
            raise self._ios_recovery_error(
                400, "validation_failed",
                "started_at is outside the 28-day recovery window",
                fields={"started_at": "outside the 28-day recovery window"},
            )
        if ended_at < started_at or ended_at > now + datetime.timedelta(minutes=5):
            raise self._ios_recovery_error(
                400, "validation_failed",
                "ended_at must fall between started_at and five minutes from now",
                fields={"ended_at": "outside the session bounds"},
            )
        not_recorded = body.get("not_recorded", False)
        if not isinstance(not_recorded, bool):
            raise self._ios_recovery_error(
                400, "validation_failed", "not_recorded must be true or false",
                fields={"not_recorded": "must be true or false"},
            )
        try:
            rpe = _number(body.get("session_rpe"))
            duration = _number(body.get("duration_min"))
        except (TypeError, ValueError) as exc:
            raise self._ios_recovery_error(
                400, "validation_failed", str(exc)
            ) from exc
        if (rpe is None) == (not not_recorded):
            raise self._ios_recovery_error(
                400, "session_rpe_required",
                "session_rpe is required, or mark it not recorded",
                fields={"session_rpe": "required unless not_recorded is true"},
            )
        if rpe is not None and not 1 <= rpe <= 10:
            raise self._ios_recovery_error(
                400, "validation_failed", "session_rpe must be between 1 and 10",
                fields={"session_rpe": "must be 1-10"},
            )
        if duration is not None and duration <= 0:
            raise self._ios_recovery_error(
                400, "validation_failed", "duration_min must be positive",
                fields={"duration_min": "must be positive"},
            )
        productivity = body.get("productivity")
        if productivity not in (None, "") and (
            isinstance(productivity, bool)
            or not isinstance(productivity, int)
            or not 1 <= productivity <= 5
        ):
            raise self._ios_recovery_error(
                400, "validation_failed",
                "productivity must be an integer from 1 to 5",
                fields={"productivity": "must be an integer from 1 to 5"},
            )
        productivity_value: int | None = (
            productivity if isinstance(productivity, int) else None
        )
        notes = body.get("notes")
        if notes is not None and not isinstance(notes, str):
            raise self._ios_recovery_error(
                400, "validation_failed", "notes must be a string",
                fields={"notes": "must be a string"},
            )
        raw_pending = body.get("pending_devices")
        pending_devices: list[str] | None = None
        if raw_pending is not None:
            if not isinstance(raw_pending, list) or any(
                not isinstance(item, str) or not item.strip() or len(item) > 64
                for item in raw_pending
            ):
                raise self._ios_recovery_error(
                    400, "validation_failed",
                    "pending_devices must be a list of device ids",
                    fields={"pending_devices": "must be a list of device ids"},
                )
            pending_devices = sorted({item.strip() for item in raw_pending})
        captured_session_type = body.get("session_type")
        if captured_session_type is not None and (
            captured_session_type not in workout.MANUAL_RECOVERY_SESSION_TYPES
        ):
            raise self._ios_recovery_error(
                400, "validation_failed", "session_type is not a session type",
                fields={"session_type": "must be a session type"},
            )
        captured_for_date = body.get("for_date")
        if captured_for_date is not None:
            try:
                captured_for_date = datetime.date.fromisoformat(
                    str(captured_for_date)
                ).isoformat()
            except ValueError as exc:
                raise self._ios_recovery_error(
                    400, "validation_failed", "for_date must be YYYY-MM-DD",
                    fields={"for_date": "must be YYYY-MM-DD"},
                ) from exc
        raw_source_ids = self._ios_recovery_list(
            body, "source_operation_ids", 1000
        )
        source_operation_ids = [
            self._ios_recovery_operation_id(item, "source_operation_ids")
            for item in raw_source_ids
        ]
        sets = self._ios_recovery_sets(
            conn,
            self._ios_recovery_list(body, "sets", self.MANUAL_RECOVERY_MAX_SETS),
        )
        forms = self._ios_recovery_forms(
            conn,
            self._ios_recovery_list(
                body, "form_ratings", self.MANUAL_RECOVERY_MAX_FORM_RATINGS
            ),
        )
        execution_events = self._ios_recovery_list(
            body, "execution_events", self.MANUAL_RECOVERY_MAX_EXECUTION_EVENTS
        )
        seen_event_ids: set[str] = set()
        for event in execution_events:
            if isinstance(event, dict) and isinstance(event.get("event_id"), str):
                event_id = event["event_id"].strip().lower()
                if event_id in seen_event_ids:
                    raise self._ios_recovery_error(
                        409, "event_conflict",
                        "duplicate event_id in recovery payload",
                    )
                seen_event_ids.add(event_id)
        execution_changes = self._ios_recovery_list(
            body, "execution_changes", self.MANUAL_RECOVERY_MAX_EXECUTION_CHANGES
        )
        for index, change in enumerate(execution_changes):
            if not isinstance(change, dict):
                raise self._ios_recovery_error(
                    400, "validation_failed",
                    f"execution_changes[{index}] must be an object",
                    fields={f"execution_changes[{index}]": "must be an object"},
                )

        preserved_pairing, caller_pairing = self._ios_preserved_context()
        row = ios_workflow.get_plan(conn, issued_plan_id, device["device_id"])
        plan_row_found = row is not None and row["pairing_device_id"] in {
            caller_pairing, preserved_pairing,
        }
        server_reasons: list[str] = []
        veto_issues: list[str] = []
        if plan_row_found:
            assert row is not None
            preserved_plan = (
                preserved_pairing is not None
                and row["pairing_device_id"] == preserved_pairing
            )
            if row["execution_id"] and str(row["execution_id"]) != execution_id:
                raise self._ios_recovery_error(
                    409, "execution_id_mismatch",
                    "this recovery names a different execution than the plan",
                    details={"execution_id": row["execution_id"]},
                )
            server_reasons, veto_issues = self._ios_recovery_eligibility(
                conn, row,
                preserved_plan=preserved_plan,
                started_at=started_at,
                refusal_code=str(refusal_code),
                execution_id=execution_id,
            )
            session_type = (
                row["session_type"]
                if row["session_type"] in workout.MANUAL_RECOVERY_SESSION_TYPES
                else captured_session_type or "unknown"
            )
            for_date = str(row["for_date"])
        else:
            # Absent row or another pairing's row: indistinguishable to the caller,
            # and eligible only as plan_not_found with the captured identity. An
            # execution that belongs to a different plan of this pairing is a
            # mismatch, never a second session for the same execution.
            by_execution = conn.execute(
                "SELECT issued_plan_id, pairing_device_id FROM ios_issued_plan "
                "WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            if by_execution is not None and by_execution["pairing_device_id"] in {
                caller_pairing, preserved_pairing,
            }:
                raise self._ios_recovery_error(
                    409, "execution_id_mismatch",
                    "this execution belongs to a different issued plan",
                    details={"issued_plan_id": by_execution["issued_plan_id"]},
                )
            if refusal_code != "plan_not_found":
                raise self._ios_recovery_error(
                    404, "plan_not_found", "issued plan not found"
                )
            if captured_session_type is None:
                raise self._ios_recovery_error(
                    400, "validation_failed",
                    "session_type is required when the plan row is not found",
                    fields={"session_type": "required"},
                )
            server_reasons = ["plan_not_found"]
            session_type = captured_session_type
            for_date = captured_for_date or started_at.astimezone(
                plan_validity.LONDON
            ).date().isoformat()

        created = workout.start_manual_recovery(
            conn,
            for_date=for_date,
            session_type=str(session_type),
            started_at=started_at.isoformat(),
            owner_device_id=device["device_id"],
            recovered_from_issued_plan_id=issued_plan_id,
            recovered_execution_id=execution_id,
            recovery_payload_hash=payload_hash,
        )
        workout_id = str(created["workout_id"])
        stripped_attributions = []
        origin_device_ids: list[str] = []
        for payload in sets:
            if payload["plan_item_index"] is not None or \
                    payload["substitutes_plan_item_index"] is not None:
                stripped_attributions.append({
                    "exercise_id": payload["exercise_id"],
                    "set_index": payload["set_index"],
                    "plan_item_index": payload["plan_item_index"],
                    "substitutes_plan_item_index":
                        payload["substitutes_plan_item_index"],
                    "source_operation_id": payload["source_operation_id"],
                })
            if payload["origin_device_id"] \
                    and payload["origin_device_id"] not in origin_device_ids:
                origin_device_ids.append(payload["origin_device_id"])
            try:
                workout.add_set(
                    conn, workout_id,
                    exercise_id=payload["exercise_id"],
                    load_kg=payload["load_kg"],
                    reps=payload["reps"],
                    rir=payload["rir"],
                    velocity=payload["velocity"],
                    source="manual",
                    set_index=payload["set_index"],
                    # Plan attribution is audit-only in recovery: stored sets are
                    # unattributed extra work, never matched to the refused plan.
                    plan_item_index=None,
                    substitutes_plan_item_index=None,
                    rep_velocities=payload["rep_velocities"],
                    performed_at=payload["performed_at"],
                    origin_device_id=payload["origin_device_id"],
                    operation_id=payload["source_operation_id"],
                    performed_future_tolerance_minutes=5,
                )
            except workout.SetIndexConflict as exc:
                raise self._ios_recovery_error(
                    400, "set_index_conflict", str(exc)
                ) from exc
            except ValueError as exc:
                raise self._ios_recovery_error(
                    400, "validation_failed", str(exc)
                ) from exc
        for form in forms:
            if form["origin_device_id"] \
                    and form["origin_device_id"] not in origin_device_ids:
                origin_device_ids.append(form["origin_device_id"])
            try:
                workout.set_form_rating(
                    conn, workout_id,
                    exercise_id=form["exercise_id"],
                    rating=form["rating"],
                    note=form["note"],
                    allow_unplanned=True,
                    operation_id=form["source_operation_id"],
                )
            except ValueError as exc:
                raise self._ios_recovery_error(
                    400, "validation_failed", str(exc)
                ) from exc
        try:
            workout.end(
                conn, workout_id,
                session_rpe=rpe,
                not_recorded=not_recorded,
                duration_min=duration,
                productivity=productivity_value,
                notes=notes or None,
                ended_at=ended_at.isoformat(),
                pending_devices=pending_devices,
                device_id=device["device_id"],
                ended_future_tolerance_minutes=5,
            )
        except ValueError as exc:
            raise self._ios_recovery_error(
                400, "validation_failed", str(exc)
            ) from exc
        # Execution telemetry through the existing path, chunked at its batch cap;
        # event_id dedupe/conflict semantics are that path's own.
        for offset in range(0, len(execution_events), workout_execution.MAX_EVENTS):
            workout_execution.record_events(
                conn,
                workout_id=workout_id,
                device_id=device["device_id"],
                events=execution_events[offset:offset + workout_execution.MAX_EVENTS],
                preserved_pairing=preserved_pairing,
            )
        workout.record_manual_recovery_audit(conn, workout_id, {
            "issued_plan_id": issued_plan_id,
            "execution_id": execution_id,
            "refusal_code": refusal_code,
            "server_reasons": server_reasons,
            "plan_row_found": plan_row_found,
            "preserved_pairing": preserved_pairing,
            "caller_pairing": caller_pairing,
            "committing_device_id": device["device_id"],
            "origin_device_ids": origin_device_ids,
            "source_operation_ids": source_operation_ids,
            "stripped_plan_attributions": stripped_attributions,
            "execution_changes": execution_changes,
            "constraint_veto_issues": veto_issues,
            "captured_session_type": captured_session_type,
            "captured_for_date": captured_for_date,
            "recovery_payload_hash": payload_hash,
        })
        return 201, self._ios_recovery_response(
            conn, workout_id, already_recovered=False
        )

    def _ios_workout(self, conn, workout_id: str, *, allow_completed: bool = False,
                     allow_abandoned: bool = False) -> dict:
        data = workout.get(conn, workout_id)
        if data is None:
            raise ios_workflow.IOSWorkflowError(
                404, "workout_not_found", "workout not found"
            )
        if allow_completed and data["status"] == "completed":
            # A late set is judged by the reconciliation window, not by the status guard.
            return data
        if allow_abandoned and data["status"] == "abandoned":
            return data
        if data["status"] != "in_progress":
            raise ios_workflow.IOSWorkflowError(
                409, "workout_not_active", "workout is not in progress",
                details={"status": data["status"]},
            )
        return data

    def _ios_recovery_origin(self, conn, origin_device_id: str) -> None:
        """Validate a manual-recovery origin device against caller/preserved pairing.

        The origin must be a known device of the caller's pairing or the validated
        preserved pairing. A revoked origin is accepted only under the preserved
        pairing — that is the credential-wipe case the header exists for; a revoked
        watch of the live pairing is unknown work, exactly as on the set route.
        """
        preserved_pairing, caller_pairing = self._ios_preserved_context()
        origin = conn.execute(
            "SELECT revoked_at FROM ios_device WHERE device_id = ?",
            (origin_device_id,),
        ).fetchone()
        if origin is None:
            raise ios_workflow.IOSWorkflowError(
                400, "origin_device_unknown",
                "origin_device_id is not a known device",
                fields={"origin_device_id": "unknown"},
            )
        origin_pairing = ios_workflow.pairing_device_id(conn, origin_device_id)
        if origin_pairing not in {caller_pairing, preserved_pairing}:
            raise ios_workflow.IOSWorkflowError(
                403, "origin_not_in_pairing",
                "origin_device_id does not belong to the caller or preserved pairing",
                fields={"origin_device_id": "not in pairing"},
            )
        if origin["revoked_at"] is not None and origin_pairing != preserved_pairing:
            raise ios_workflow.IOSWorkflowError(
                400, "origin_device_unknown",
                "origin_device_id is not a live device",
                fields={"origin_device_id": "unknown or revoked"},
            )

    def _ios_set_payload(self, conn, workout_id: str, body: dict, *,
                         recovery_pairings: set[str] | None = None) -> dict:
        """Validate one iOS set payload and return the values ``workout.add_set`` accepts.

        Ranges are checked here rather than in the model so a malformed request is a 400 with
        field details. An origin device must be live and belong to the workout's pairing, except
        under a validated preserved-replay header for a workout whose plan belongs to that old
        pairing: then the old pairing (including a revoked watch) and the current pairing are
        both valid origins, so preserved work can bind to the workout it was captured on.
        Per-rep velocities must map onto real reps without duplicates. ``performed_at`` is the
        device's timestamp and is validated by the model against the session bounds.

        `recovery_pairings` is the manual-recovery path, where no workout exists yet to
        resolve a pairing from: the origin must belong to the caller or preserved
        pairing, and a revoked origin is accepted only under the preserved pairing.
        """
        exercise_id = body.get("exercise_id")
        if not isinstance(exercise_id, str) or not exercise_id.strip():
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "exercise_id is required",
                fields={"exercise_id": "required"},
            )
        try:
            reps = _integer(body.get("reps"))
            rir = _integer(body.get("rir"))
            load = _number(body.get("load_kg"))
            velocity = _number(body.get("velocity_mps"))
            set_index = _integer(body.get("set_index"))
            plan_item_index = _integer(body.get("plan_item_index"))
            substitutes_plan_item_index = _integer(
                body.get("substitutes_plan_item_index")
            )
        except (TypeError, ValueError) as exc:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", str(exc)
            ) from exc
        if reps is None:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "reps is required",
                fields={"reps": "required"},
            )
        if reps < 0:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "reps cannot be negative",
                fields={"reps": "must be non-negative"},
            )
        if rir is not None and not 0 <= rir <= 6:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "RIR must be 0-6",
                fields={"rir": "must be 0-6"},
            )
        if load is not None and load < 0:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "load cannot be negative",
                fields={"load_kg": "must be non-negative"},
            )
        if velocity is not None and velocity <= 0:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "velocity_mps must be positive when present",
                fields={"velocity_mps": "must be positive"},
            )
        if set_index is not None and set_index < 1:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "set_index must be positive",
                fields={"set_index": "must be positive"},
            )
        for field, value in (
            ("plan_item_index", plan_item_index),
            ("substitutes_plan_item_index", substitutes_plan_item_index),
        ):
            if value is not None and value < 0:
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed", f"{field} must be non-negative",
                    fields={field: "must be non-negative"},
                )
        origin_device_id = body.get("origin_device_id")
        if origin_device_id is not None:
            if not isinstance(origin_device_id, str) or not origin_device_id.strip():
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed", "origin_device_id must be a non-empty string",
                    fields={"origin_device_id": "must be a non-empty string"},
                )
            origin_device_id = origin_device_id.strip()
            origin = conn.execute(
                "SELECT parent_device_id, revoked_at FROM ios_device WHERE device_id = ?",
                (origin_device_id,),
            ).fetchone()
            issued = conn.execute(
                "SELECT pairing_device_id FROM ios_issued_plan WHERE workout_id = ?",
                (workout_id,),
            ).fetchone()
            preserved_pairing, caller_pairing = self._ios_preserved_context()
            preserved_workout = (
                preserved_pairing is not None
                and issued is not None
                and issued["pairing_device_id"] == preserved_pairing
            )
            origin_pairing = (
                ios_workflow.pairing_device_id(conn, origin_device_id)
                if origin is not None else None
            )
            if recovery_pairings is not None:
                self._ios_recovery_origin(conn, origin_device_id)
            elif preserved_workout and origin_pairing in {
                preserved_pairing, caller_pairing,
            }:
                # Preserved record captured on the old pairing (possibly by its now-revoked
                # watch) or new work recorded on the preserved workout by the current pairing.
                pass
            else:
                if origin is None or origin["revoked_at"] is not None:
                    raise ios_workflow.IOSWorkflowError(
                        400, "origin_device_unknown",
                        "origin_device_id is not a live device",
                        fields={"origin_device_id": "unknown or revoked"},
                    )
                if issued is not None and origin_pairing != issued["pairing_device_id"]:
                    raise ios_workflow.IOSWorkflowError(
                        403, "origin_not_in_pairing",
                        "origin_device_id does not belong to this workout's pairing",
                        fields={"origin_device_id": "not in pairing"},
                    )
        performed_at = body.get("performed_at")
        if performed_at is not None and not isinstance(performed_at, str):
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "performed_at must be an ISO-8601 string",
                fields={"performed_at": "must be an ISO-8601 string"},
            )
        raw_reps = body.get("rep_velocities")
        rep_velocities: list[dict] | None = None
        if raw_reps is not None:
            if not isinstance(raw_reps, list):
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed", "rep_velocities must be a list",
                    fields={"rep_velocities": "must be a list"},
                )
            rep_velocities = []
            seen_indexes: set[int] = set()
            for position, item in enumerate(raw_reps, start=1):
                if not isinstance(item, dict):
                    raise ios_workflow.IOSWorkflowError(
                        400, "validation_failed", "rep velocity must be an object",
                        fields={f"rep_velocities[{position - 1}]": "must be an object"},
                    )
                try:
                    rep_index = _integer(item.get("rep_index", position))
                    rep_velocity = _number(item.get("velocity_mps"))
                except (TypeError, ValueError) as exc:
                    raise ios_workflow.IOSWorkflowError(
                        400, "validation_failed", str(exc),
                        fields={f"rep_velocities[{position - 1}]": str(exc)},
                    ) from exc
                if rep_index is None or rep_index < 1:
                    raise ios_workflow.IOSWorkflowError(
                        400, "validation_failed", "per-rep index must be positive",
                        fields={f"rep_velocities[{position - 1}].rep_index": "must be positive"},
                    )
                if rep_index > reps:
                    raise ios_workflow.IOSWorkflowError(
                        400, "validation_failed",
                        f"per-rep index {rep_index} exceeds reps {reps}",
                        fields={f"rep_velocities[{position - 1}].rep_index": "exceeds reps"},
                    )
                if rep_index in seen_indexes:
                    raise ios_workflow.IOSWorkflowError(
                        400, "validation_failed", "duplicate per-rep index",
                        fields={f"rep_velocities[{position - 1}].rep_index": "duplicate"},
                    )
                if rep_velocity is None or rep_velocity <= 0:
                    raise ios_workflow.IOSWorkflowError(
                        400, "validation_failed", "per-rep velocity must be positive",
                        fields={f"rep_velocities[{position - 1}].velocity_mps": "must be positive"},
                    )
                seen_indexes.add(rep_index)
                rep_velocities.append({
                    "rep_index": rep_index,
                    "velocity_mps": rep_velocity,
                })
        return {
            "exercise_id": exercise_id.strip(),
            "load_kg": load,
            "reps": reps,
            "rir": rir,
            "velocity": velocity,
            "set_index": set_index,
            "plan_item_index": plan_item_index,
            "substitutes_plan_item_index": substitutes_plan_item_index,
            "rep_velocities": rep_velocities,
            "performed_at": performed_at,
            "origin_device_id": origin_device_id,
        }

    def _ios_workout_set(self, conn, workout_id: str, body: dict) -> dict:
        """Append one performed set for the authenticated iOS device.

        A completed session only accepts a late set while a reconciliation window is open; a
        never-reconciled session keeps the old 409 contract. The model decides late versus
        normal from the session state, so this handler only validates and forwards.
        """
        self._ios_closed_fields(body, {
            "exercise_id", "load_kg", "reps", "rir", "velocity_mps",
            "set_index", "plan_item_index", "substitutes_plan_item_index",
            "rep_velocities", "performed_at", "origin_device_id",
        })
        data = self._ios_workout(conn, workout_id, allow_completed=True)
        if data["status"] == "completed":
            window_state = reconciliation.state(conn, workout_id)["state"]
            if window_state != "open":
                # Preserved work kept beyond the receipt window may replay an already-applied
                # set after the session completed. Acknowledging the exact set keeps that
                # replay idempotent; anything else keeps the existing refusal or preservation.
                replayed = self._ios_preserved_set_replay(conn, workout_id, body)
                if replayed is not None:
                    return replayed
            if window_state == "none":
                # A session that never expected another device keeps the old contract exactly:
                # a set against a completed workout is 409 workout_not_active, not a validation
                # error. Only a session with an open reconciliation window accepts late work.
                raise ios_workflow.IOSWorkflowError(
                    409, "workout_not_active", "workout is not in progress",
                    details={"status": data["status"]},
                )
        payload = self._ios_set_payload(conn, workout_id, body)
        try:
            updated = workout.add_set(
                conn, workout_id,
                **payload,
                source="manual",
                # The model decides: in-progress is normal, completed is late (D8), and an
                # abandoned session is still refused.
                late=True,
                operation_id=getattr(self, "_ios_operation_id", None),
            )
        except reconciliation.WindowClosed:
            # Handled above the transaction wrapper, which is where the rejected arrival can be
            # preserved after the rollback.
            raise
        except workout.SetIndexConflict as exc:
            raise ios_workflow.IOSWorkflowError(
                400, "set_index_conflict", str(exc)
            ) from exc
        except ValueError as exc:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", str(exc)
            ) from exc
        if workout.plan_attribution_dropped(
            conn, workout_id,
            exercise_id=payload["exercise_id"],
            plan_item_index=payload["plan_item_index"],
            substitutes_plan_item_index=payload["substitutes_plan_item_index"],
        ):
            # Additive response signal: the set is preserved as extra work, and the athlete
            # must be told its plan attribution was dropped rather than silently misattributed.
            updated["attribution_dropped"] = {
                "exercise_id": payload["exercise_id"],
                "plan_item_index": payload["plan_item_index"],
                "set_index": payload["set_index"],
            }
        return updated

    def _ios_preserved_set_replay(self, conn, workout_id: str, body: dict) -> dict | None:
        """Acknowledge an exact preserved set replay whose receipt has expired.

        Only applies to a workout whose plan belongs to the validated preserved pairing, and
        only when the identical set is already stored. New work on a completed session keeps
        the existing no-window refusal and closed-window preservation.
        """
        preserved_pairing, _caller_pairing = self._ios_preserved_context()
        if preserved_pairing is None:
            return None
        if ios_workflow.workout_plan_pairing(conn, workout_id) != preserved_pairing:
            return None
        payload = self._ios_set_payload(conn, workout_id, body)
        try:
            return workout.matching_set(conn, workout_id, **payload, source="manual")
        except ValueError as exc:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", str(exc)
            ) from exc

    def _ios_workout_execution_events(
        self, conn, workout_id: str, body: dict, device_id: str
    ) -> dict:
        self._ios_closed_fields(body, {"events"})
        preserved_pairing, _caller_pairing = self._ios_preserved_context()
        return workout_execution.record_events(
            conn,
            workout_id=workout_id,
            device_id=device_id,
            events=body.get("events"),
            preserved_pairing=preserved_pairing,
        )

    def _ios_workout_execution_change(
        self, conn, workout_id: str, body: dict, device_id: str
    ) -> dict:
        """Append one phone-authored substitution or addition (D9, DEC-RESOLVER-23).

        Preferred: the phone applies the issued load catalogue and sends `prefill_load_kg`; the
        server verifies it against the same snapshot and records whether it agreed. A catalogue
        version with no value records a catalogue miss. There is no legacy
        `prefill_requested` flag; a client that sends neither asks the server to solve.
        """
        self._ios_closed_fields(body, {
            "event_id", "change", "plan_item_index", "after_item_index",
            "exercise_id", "reps_low", "reps_high", "rir_target",
            "prefill_load_kg", "prefill_catalogue_version", "prefill_as_of",
        })
        change = body.get("change")
        if change not in workout.EXECUTION_CHANGE_TYPES:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "change must be substitution or addition",
                fields={"change": "must be substitution or addition"},
            )
        event_id = body.get("event_id")
        if not isinstance(event_id, str) or not event_id.strip():
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "event_id is required",
                fields={"event_id": "required"},
            )
        exercise_id = body.get("exercise_id")
        if not isinstance(exercise_id, str) or not exercise_id.strip():
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "exercise_id is required",
                fields={"exercise_id": "required"},
            )
        try:
            plan_item_index = _integer(body.get("plan_item_index"))
            after_item_index = _integer(body.get("after_item_index"))
            reps_low = _integer(body.get("reps_low"))
            reps_high = _integer(body.get("reps_high"))
            rir_target = _integer(body.get("rir_target"))
        except (TypeError, ValueError) as exc:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", str(exc)
            ) from exc
        try:
            supplied_prefill = _number(body.get("prefill_load_kg"))
        except (TypeError, ValueError) as exc:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "prefill_load_kg must be a number",
                fields={"prefill_load_kg": "must be a number"},
            ) from exc
        if supplied_prefill is not None and supplied_prefill < 0:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "prefill_load_kg must be non-negative",
                fields={"prefill_load_kg": "must be non-negative"},
            )
        version = body.get("prefill_catalogue_version")
        if version is not None and not isinstance(version, str):
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed",
                "prefill_catalogue_version must be a string",
                fields={"prefill_catalogue_version": "must be a string"},
            )
        # Verify against the catalogue the plan actually shipped. A different version is not an
        # error: the change is still recorded, unverified, with a reason.
        shipped = None
        plan_row = conn.execute(
            "SELECT load_catalogue_json FROM ios_issued_plan "
            "WHERE workout_id = ? ORDER BY created_at DESC LIMIT 1",
            (workout_id,),
        ).fetchone()
        if plan_row is not None and plan_row["load_catalogue_json"]:
            parsed_catalogue = json.loads(plan_row["load_catalogue_json"])
            if version in (None, "") or version == parsed_catalogue.get(
                "catalogue_version"
            ):
                shipped = parsed_catalogue
        try:
            # The response is the same execution block the GET returns, so the authoring
            # phone can apply it to its live view without a second request.
            return {"execution": workout.record_execution_change(
                conn, workout_id,
                client_event_id=event_id.strip(),
                kind=str(change),
                exercise_id=exercise_id.strip(),
                plan_item_index=plan_item_index,
                after_item_index=after_item_index,
                reps_low=reps_low,
                reps_high=reps_high,
                rir_target=rir_target,
                prefill_load_kg=supplied_prefill,
                catalogue=shipped,
                # A version with no value means the phone tried the catalogue and had nothing;
                # that is a recorded miss, not an invitation to solve on arrival.
                catalogue_attempted=version is not None and supplied_prefill is None,
                device_id=device_id,
            )}
        except reconciliation.WindowClosed:
            # Not a validation failure: the arrival is valid but late. The mutation wrapper
            # preserves it as a rejected event and answers 409, so it must reach it intact.
            raise
        except ValueError as exc:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", str(exc)
            ) from exc

    def _ios_workout_reconciliation(self, conn, workout_id: str, body: dict) -> dict:
        """Record that one expected device has nothing left to send (D8).

        Without this a session stays `open` for the whole window after the watch has already
        synced, and the phone would show a pending banner it can never clear.
        """
        self._ios_closed_fields(body, {"device_id"})
        device_id = body.get("device_id")
        if not isinstance(device_id, str) or not device_id.strip():
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "device_id is required",
                fields={"device_id": "required"},
            )
        data = workout.get(conn, workout_id)
        if data is None:
            raise ios_workflow.IOSWorkflowError(
                404, "workout_not_found", "workout not found"
            )
        if data["status"] != "completed":
            raise ios_workflow.IOSWorkflowError(
                409, "workout_not_active", "workout is not completed",
                details={"status": data["status"]},
            )
        return {
            "reconciliation": reconciliation.resolve_device(
                conn, workout_id, device_id.strip()
            )
        }

    def _ios_preserved_remove_replay(self, conn, workout_id: str, body: dict) -> dict | None:
        """Acknowledge a preserved remove replay whose set is already removed.

        Mirrors `_ios_preserved_set_replay`: only a validated preserved pairing whose plan
        owns the workout may read this acknowledgement on a completed session.
        """
        preserved_pairing, _caller_pairing = self._ios_preserved_context()
        if preserved_pairing is None:
            return None
        if ios_workflow.workout_plan_pairing(conn, workout_id) != preserved_pairing:
            return None
        try:
            set_id = _integer(body.get("set_id"))
        except (TypeError, ValueError):
            return None
        if set_id is None or set_id < 1:
            return None
        return workout.removed_set(conn, workout_id, set_id)

    def _ios_workout_remove_set(self, conn, workout_id: str, body: dict) -> dict:
        self._ios_closed_fields(body, {"set_id"})
        data = self._ios_workout(conn, workout_id, allow_completed=True)
        if data["status"] == "completed":
            window_state = reconciliation.state(conn, workout_id)["state"]
            if window_state != "open":
                # Preserved work kept beyond the receipt window may replay an already-applied
                # removal after the session completed.
                replayed = self._ios_preserved_remove_replay(conn, workout_id, body)
                if replayed is not None:
                    return replayed
            if window_state == "none":
                raise ios_workflow.IOSWorkflowError(
                    409, "workout_not_active", "workout is not in progress",
                    details={"status": data["status"]},
                )
        try:
            set_id = _integer(body.get("set_id"))
        except (TypeError, ValueError) as exc:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", str(exc)
            ) from exc
        if set_id is None or set_id < 1:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "set_id must be a positive integer",
                fields={"set_id": "must be a positive integer"},
            )
        already_removed = workout.removed_set(conn, workout_id, set_id)
        if already_removed is not None:
            return already_removed
        try:
            return workout.remove_set(conn, workout_id, set_id, late=True)
        except reconciliation.WindowClosed:
            raise
        except ValueError as exc:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", str(exc)
            ) from exc

    def _ios_workout_update_set(self, conn, workout_id: str, body: dict) -> dict:
        """Correct one performed set in place, so a correction keeps the set's identity.

        Without this the client can only remove and re-add, which changes the set id and index,
        breaks any telemetry or per-rep link, and leaves a deletion behind if the re-add fails.
        """
        self._ios_closed_fields(
            body, {"set_id", "exercise_id", "load_kg", "reps", "rir", "velocity_mps"}
        )
        data = self._ios_workout(conn, workout_id, allow_completed=True)
        if data["status"] == "completed" and reconciliation.state(
            conn, workout_id
        )["state"] == "none":
            raise ios_workflow.IOSWorkflowError(
                409, "workout_not_active", "workout is not in progress",
                details={"status": data["status"]},
            )
        try:
            set_id = _integer(body.get("set_id"))
            correction = _correction_values(body, velocity_key="velocity_mps")
        except (TypeError, ValueError) as exc:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", str(exc)
            ) from exc
        if set_id is None or set_id < 1:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "set_id must be a positive integer",
                fields={"set_id": "must be a positive integer"},
            )
        try:
            return workout.update_set(
                conn, workout_id, set_id, late=True, **correction,
            )
        except reconciliation.Rejected:
            raise
        except reconciliation.WindowClosed:
            raise
        except ValueError as exc:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", str(exc)
            ) from exc

    def _ios_workout_form(self, conn, workout_id: str, body: dict) -> dict:
        self._ios_closed_fields(body, {"exercise_id", "rating", "note"})
        data = self._ios_workout(conn, workout_id, allow_completed=True)
        if data["status"] == "completed" and reconciliation.state(
            conn, workout_id
        )["state"] == "none":
            # Unchanged contract for a session that never expected another device.
            raise ios_workflow.IOSWorkflowError(
                409, "workout_not_active", "workout is not in progress",
                details={"status": data["status"]},
            )
        exercise_id = body.get("exercise_id")
        if not isinstance(exercise_id, str) or not exercise_id.strip():
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "exercise_id is required",
                fields={"exercise_id": "required"},
            )
        try:
            rating = _integer(body.get("rating"))
        except (TypeError, ValueError) as exc:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "rating must be an integer",
                fields={"rating": "must be an integer"},
            ) from exc
        if rating is None or not 1 <= rating <= 5:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "rating must be 1-5",
                fields={"rating": "must be 1-5"},
            )
        note = body.get("note")
        if note is not None and not isinstance(note, str):
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "note must be a string",
                fields={"note": "must be a string"},
            )
        try:
            return workout.set_form_rating(
                conn, workout_id, exercise_id=exercise_id.strip(),
                rating=rating, note=note or None, late=True,
            )
        except reconciliation.WindowClosed:
            # Preserved above the transaction wrapper, like a late set.
            raise
        except ValueError as exc:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", str(exc)
            ) from exc

    def _ios_workout_complete(
        self, conn, workout_id: str, body: dict, device_id: str | None = None
    ) -> dict:
        """Complete one session, or acknowledge a later finish of its already-completed session.

        A phone-held finish can arrive after another device completed the same pairing's
        workout. Inside the same pairing (or with a validated preserved header naming the
        plan's old pairing), workout.end returns the existing completion without repeating
        materialisation; it still opens the reconciliation window named by pending_devices,
        preserves an earlier finish instant as late_finish, and fills completion feedback the
        first finish left blank. A different pairing keeps the existing 409 workout_not_active.
        """
        self._ios_closed_fields(
            body,
            {"session_rpe", "not_recorded", "duration_min", "notes", "ended_at",
             "productivity", "pending_devices"},
        )
        preserved_pairing, caller_pairing = self._ios_preserved_context()
        plan_pairing = ios_workflow.workout_plan_pairing(conn, workout_id)
        same_finish_pairing = plan_pairing is not None and plan_pairing in (
            preserved_pairing, caller_pairing
        )
        self._ios_workout(conn, workout_id, allow_completed=same_finish_pairing)
        not_recorded = body.get("not_recorded", False)
        if not isinstance(not_recorded, bool):
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "not_recorded must be true or false",
                fields={"not_recorded": "must be true or false"},
            )
        try:
            rpe = _number(body.get("session_rpe"))
            duration = _number(body.get("duration_min"))
        except (TypeError, ValueError) as exc:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", str(exc)
            ) from exc
        if (rpe is None) == (not not_recorded):
            raise ios_workflow.IOSWorkflowError(
                400, "session_rpe_required",
                "session_rpe is required, or mark it not recorded",
                fields={"session_rpe": "required unless not_recorded is true"},
            )
        if rpe is not None and not 1 <= rpe <= 10:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "session_rpe must be between 1 and 10",
                fields={"session_rpe": "must be 1-10"},
            )
        if duration is not None and duration <= 0:
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "duration_min must be positive",
                fields={"duration_min": "must be positive"},
            )
        productivity = body.get("productivity")
        if productivity not in (None, "") and (
            isinstance(productivity, bool)
            or not isinstance(productivity, int)
            or not 1 <= productivity <= 5
        ):
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "productivity must be an integer from 1 to 5",
                fields={"productivity": "must be an integer from 1 to 5"},
            )
        productivity_value: int | None = (
            productivity if isinstance(productivity, int) else None
        )
        notes = body.get("notes")
        if notes is not None and not isinstance(notes, str):
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "notes must be a string",
                fields={"notes": "must be a string"},
            )
        ended_at = body.get("ended_at")
        if ended_at is not None and not isinstance(ended_at, str):
            raise ios_workflow.IOSWorkflowError(
                400, "validation_failed", "ended_at must be an ISO-8601 string",
                fields={"ended_at": "must be an ISO-8601 string"},
            )
        raw_pending = body.get("pending_devices")
        pending_devices: list[str] | None = None
        if raw_pending is not None:
            if not isinstance(raw_pending, list) or any(
                not isinstance(item, str) or not item.strip() or len(item) > 64
                for item in raw_pending
            ):
                raise ios_workflow.IOSWorkflowError(
                    400, "validation_failed",
                    "pending_devices must be a list of device ids",
                    fields={"pending_devices": "must be a list of device ids"},
                )
            pending_devices = sorted({item.strip() for item in raw_pending})
        return workout.end(
            conn, workout_id,
            session_rpe=rpe,
            not_recorded=not_recorded,
            duration_min=duration,
            productivity=productivity_value,
            notes=notes or None,
            ended_at=ended_at,
            pending_devices=pending_devices,
            device_id=device_id,
        )

    def _ios_workout_abandon(self, conn, workout_id: str, body: dict) -> dict:
        self._ios_closed_fields(body, set())
        data = self._ios_workout(conn, workout_id, allow_abandoned=True)
        if data["status"] == "abandoned":
            # Expired-receipt replay of a committed abandon is a no-op acknowledgement.
            return data
        return workout.abandon(conn, workout_id)

    def _monitoring_analysis(self, as_of: str) -> dict:
        key = (
            "monitoring-analysis", str(self.db_path), _db_stamp(self.db_path),
            as_of, monitoring_analysis_feature.ANALYSIS_VERSION,
        )
        cached = _cache_get(key)
        if cached is not None:
            return cached
        value = self._with_analysis_conn(
            lambda c: monitoring_analysis_feature.build_analysis(c, as_of=as_of)
        )
        _cache_set(key, value)
        return value

    def _performance_ratios_cached(self, query: dict) -> dict:
        to_date = query.get("to", [datetime.date.today().isoformat()])[0]
        from_date = query.get("from", [to_date])[0]
        relationship_id = query.get("relationship_id", [None])[0]
        key = (
            "performance-ratios", str(self.db_path), _db_stamp(self.db_path),
            from_date, to_date, relationship_id,
        )
        cached = _cache_get(key)
        if cached is not None:
            return cached
        value = self._with_conn(lambda c: self._performance_ratios(c, query))
        _cache_set(key, value)
        return value

    # --- routes -----------------------------------------------------------
    def do_GET(self) -> None:
        """Serve one read-only GET request.

        iOS routes are delegated to ``_ios_get`` before the browser API table, so the two
        authentication and error contracts never mix. Every remaining branch is a thin delegation
        to a feature function; a parse or domain error is rendered by the shared handler as the
        JSON error envelope.
        """
        path = unquote(urlparse(self.path).path)

        self._request_started_at = time.monotonic()
        if path.startswith("/api/ios/v1/workouts/") and path.endswith("/summary"):
            message = f"iOS workout summary started: {path}"
            LOGGER.info(message)
            print(message, flush=True)
        if path == "/api/ios/v1" or path.startswith("/api/ios/v1/"):
            self._ios_get(path)
            return
        self._response_sent = False
        try:
            if self._dispatch_get_0(path) or self._response_sent:
                return
            if self._dispatch_get_1(path) or self._response_sent:
                return
            if self._dispatch_get_2(path) or self._response_sent:
                return
            if self._dispatch_get_3(path) or self._response_sent:
                return
            if self._dispatch_get_4(path) or self._response_sent:
                return
            if self._dispatch_get_5(path) or self._response_sent:
                return
            self._error(404, "not found")
        except workout.WorkoutNotCompleted as exc:
            self._error(409, str(exc))
        except UnknownSessionError as exc:
            self._error(404, str(exc))
        except time_fit_mod.SessionTargetRequired as exc:
            self._error(400, str(exc), {"max_session_minutes": "required"})
        except schedule_mod.NoSessionAvailable as exc:
            self._no_session_available(exc)
        except (ValueError, KeyError) as exc:
            self._error(400, str(exc))
        except Exception as exc:
            if database_transfer.is_transfer_error(exc):
                self._database_transfer_error(exc)
            else:
                self._unhandled(exc, f"GET {self.path}")

    def do_DELETE(self) -> None:
        path = unquote(urlparse(self.path).path)
        if path == "/api/ios/v1" or path.startswith("/api/ios/v1/"):
            self._ios_delete()
            return
        self._error(405, "method not allowed")

    def do_POST(self) -> None:
        """Serve one mutating POST request.

        iOS mutations are delegated to ``_ios_post``; browser mutations follow below. Branches are
        grouped by feature family and call the same functions the CLI uses, so behaviour has one
        implementation.
        """
        path = unquote(urlparse(self.path).path)

        if path == "/api/ios/v1/pair":
            self._ios_pair()
            return
        if path == "/api/ios/v1" or path.startswith("/api/ios/v1/"):
            self._ios_post()
            return
        self._response_sent = False
        try:
            if path == "/api/database/restore":
                self._database_restore_upload()
                return
            body = self._body()
            # --- import, deload and workout mutations ---
            if self._dispatch_post_0(path, body) or self._response_sent:
                return
            if self._dispatch_post_1(path, body) or self._response_sent:
                return
            if self._dispatch_post_2(path, body) or self._response_sent:
                return
            if self._dispatch_post_3(path, body) or self._response_sent:
                return
            self._error(404, "not found")
        except UnknownSessionError as exc:
            self._error(404, str(exc))
        except RequestError as exc:
            if exc.close:
                self.close_connection = True
            self._error(exc.status, exc.message, code=exc.code)
        except FieldError as exc:
            self._error(400, str(exc), exc.fields)
        except time_fit_mod.SessionTargetRequired as exc:
            self._error(400, str(exc), {"max_session_minutes": "required"})
        except schedule_mod.NoSessionAvailable as exc:
            self._no_session_available(exc)
        except (ValueError, KeyError) as exc:
            self._error(400, str(exc))
        except Exception as exc:
            if database_transfer.is_transfer_error(exc):
                self._database_transfer_error(exc)
            else:
                self._unhandled(exc, f"POST {self.path}")

    def _dispatch_get_0(self, path: str) -> bool:
        """Dispatch one group of browser routes; True when a branch handled the path."""
        if path == "/":
            self._serve_file(STATIC / "index.html", "text/html; charset=utf-8")
        elif path.startswith("/static/"):
            self._serve_file(STATIC / Path(path).name,
                             mimetypes.guess_type(path)[0] or "application/octet-stream")
        elif path == "/api/settings":
            self._json(200, self._with_conn(lambda c: self._settings(c)))
        elif path == "/api/database/status":
            self._json(200, database_transfer.status_payload(self.db_path))
        elif path.startswith("/api/database/exports/"):
            name = path[len("/api/database/exports/"):]
            self._serve_download(database_transfer.download_path(self.db_path, name))
        # --- settings, resolver policy and prescription jobs ---
        elif path == "/api/settings/ios":
            self._json(200, ios_config.describe_config())
        elif path == "/api/settings/monitoring":
            self._json(200, config_inventory.build_inventory())
        elif path == "/api/settings/drop/window":
            query = parse_qs(urlparse(self.path).query)
            day = query.get("date", [None])[0] or datetime.date.today().isoformat()
            self._json(200, self._with_conn(
                lambda c: self._drop_confirmation_window(c, day)
            ))
        elif path == "/api/modalities":
            query = parse_qs(urlparse(self.path).query)
            day = query.get("date", [None])[0] or datetime.date.today().isoformat()
            self._json(200, self._with_conn(lambda c: modalities.state(c, day)))
        elif path.startswith("/api/modalities/"):
            query = parse_qs(urlparse(self.path).query)
            day = query.get("date", [None])[0] or datetime.date.today().isoformat()
            module_id = path.rsplit("/", 1)[-1]
            self._json(200, self._with_conn(
                lambda c: modalities.show(c, module_id, day)
            ))
        elif path == "/api/settings/volume":
            query = parse_qs(urlparse(self.path).query)
            day = query.get("date", [None])[0] or datetime.date.today().isoformat()
            self._json(200, self._with_conn(lambda c: self._volume_settings(c, day)))
        elif path == "/api/settings/profile":
            query = parse_qs(urlparse(self.path).query)
            day = query.get("date", [None])[0] or datetime.date.today().isoformat()
            self._json(200, self._with_conn(lambda c: settings_profile.state(c, day)))
        elif path == "/api/resolver/policy":
            try:
                self._json(200, resolver_admin.policy_state())
            except resolver_policy.ResolverPolicyError as exc:
                raise FieldError(str(exc), {"policy": str(exc)}) from exc
        elif path == "/api/resolver/dwell":
            self._json(200, self._with_conn(self._resolver_dwell))
        elif path == "/api/regime":
            query = parse_qs(urlparse(self.path).query)
            self._json(200, self._with_conn(lambda c: regime_feature.detect(
                c,
                weeks=int(query.get("weeks", ["8"])[0]),
                on_date=query.get("date", [None])[0],
            )))
        elif path == "/api/overview":
            self._json(200, self._with_conn(self._overview))
        elif path == "/api/ios/plans":
            self._json(200, self._with_conn(self._web_ios_plans))
        elif path == "/api/plan/current":
            self._json(200, self._with_conn(plan_amendments.current_shared_plan))
        elif path == "/api/ios/devices":
            self._json(200, self._with_conn(
                lambda c: {"devices": ios_devices.list_devices(c)}
            ))
        elif path == "/api/scheduler/jobs":
            self._json(200, self._with_conn(scheduler_admin.jobs_status))
        # --- active workout, performance and monitoring ---
        elif path == "/api/workout/active":
            self._json(200, self._with_conn(
                lambda c: {"workout": workout.active_workout(c)}
            ))
        elif path.startswith("/api/workout/") and path.endswith("/stats"):
            workout_id = path[len("/api/workout/"):-len("/stats")].strip("/")
            self._json(200, self._with_conn(
                lambda c: {"stats": self._workout_stats_or_error(c, workout_id)}
            ))
        elif path.startswith("/api/workout/") and path.endswith("/summary"):
            workout_id = path[len("/api/workout/"):-len("/summary")].strip("/")
            self._json(200, self._with_conn(
                lambda c: {"summary": self._summary_or_error(c, workout_id)}
            ))
        return False

    def _dispatch_get_1(self, path: str) -> bool:
        """Dispatch one group of browser routes; True when a branch handled the path."""
        if path.startswith("/api/workout/"):
            workout_id = path.rsplit("/", 1)[-1]
            self._json(200, self._with_conn(
                lambda c: {"workout": self._workout_or_404(c, workout_id)}
            ))
        elif path == "/api/performance/e1rm":
            query = parse_qs(urlparse(self.path).query)
            self._json(200, self._with_conn(
                lambda c: self._performance_e1rm(c, query)
            ))
        elif path == "/api/performance/dose":
            query = parse_qs(urlparse(self.path).query)
            self._json(200, self._with_conn(
                lambda c: self._performance_dose(c, query)
            ))
        elif path == "/api/performance/ratios":
            query = parse_qs(urlparse(self.path).query)
            self._json(200, self._performance_ratios_cached(query))
        elif path == "/api/performance/vbt":
            query = parse_qs(urlparse(self.path).query)
            to_date = query.get("to", [datetime.date.today().isoformat()])[0]
            try:
                end = datetime.date.fromisoformat(to_date)
            except ValueError as exc:
                raise ValueError("from and to must be YYYY-MM-DD") from exc
            from_date = query.get(
                "from", [(end - datetime.timedelta(days=83)).isoformat()]
            )[0]
            try:
                start = datetime.date.fromisoformat(from_date)
            except ValueError as exc:
                raise ValueError("from and to must be YYYY-MM-DD") from exc
            if start > end:
                raise ValueError("from must not be after to")
            exercise_id = query.get("exercise_id", [None])[0] or None
            self._json(200, self._with_conn(lambda c: vbt_performance_feature.analyse(
                c, start=start.isoformat(), end=end.isoformat(),
                exercise_id=exercise_id,
            )))
        elif path == "/api/performance/relationship-options":
            self._json(200, self._relationship_options())
        # --- performance relationships ---
        elif path == "/api/performance/relationships":
            self._json(200, self._relationship_list())
        elif path == "/api/monitoring-analysis":
            query = parse_qs(urlparse(self.path).query)
            as_of = query.get("as_of", [datetime.date.today().isoformat()])[0]
            try:
                datetime.date.fromisoformat(as_of)
            except ValueError as exc:
                raise ValueError("as_of must be YYYY-MM-DD") from exc
            self._json(200, self._monitoring_analysis(as_of))
        # --- history, execution timing and exercise history ---
        elif path == "/api/sessions":
            self._json(200, self._with_conn(lambda c: _session_rows(c, 40)))
        elif path == "/api/history":
            query = parse_qs(urlparse(self.path).query)
            self._json(200, self._with_conn(lambda c: history.list_sessions(
                c, limit=int(query.get("limit", ["50"])[0]),
                offset=int(query.get("offset", ["0"])[0]),
                start=query.get("start", [None])[0],
                end=query.get("end", [None])[0],
            )))
        elif path == "/api/history/days":
            query = parse_qs(urlparse(self.path).query)
            self._json(200, self._with_conn(lambda c: history.list_training_days(
                c,
                limit=int(query.get("limit", ["50"])[0]),
                offset=int(query.get("offset", ["0"])[0]),
                start=query.get("start", [None])[0],
                end=query.get("end", [None])[0],
            )))
        elif path.startswith("/api/history/") and path.endswith("/hr"):
            session_id = path[len("/api/history/"):-len("/hr")].strip("/")
            if not session_id:
                self._error(404, "not found")
                return True
            payload = self._with_conn(
                lambda c: hr_recovery.history_heart_rate(c, session_id)
            )
            if payload is None:
                self._error(404, "not found")
            else:
                self._json(200, payload)
        elif path.startswith("/api/history/") and path.endswith("/execution"):
            session_id = path[len("/api/history/"):-len("/execution")].strip("/")
            if not session_id:
                self._error(404, "not found")
                return True
            workout_id = session_id
            try:
                session_detail = self._with_conn(
                    lambda c: history.detail(c, session_id)
                )
            except ValueError:
                session_detail = None
            if session_detail is not None and session_detail.get("workout_id"):
                workout_id = str(session_detail["workout_id"])
            payload = self._with_conn(
                lambda c: workout_execution.analytics(
                    c, workout_id, require_owner=False
                )
            )
            if payload is None:
                self._error(404, "execution not available")
            else:
                payload["execution"] = self._with_conn(
                    lambda c: workout.execution_view(c, workout_id)
                )
                self._json(200, payload)
        elif path.startswith("/api/history/"):
            session_id = path.rsplit("/", 1)[-1]
            self._json(200, self._with_conn(
                lambda c: history.detail(c, session_id)
            ))
        elif path == "/api/exercise-history":
            query = parse_qs(urlparse(self.path).query)
            exercise_id = query.get("exercise_id", [""])[0]
            if not exercise_id:
                raise ValueError("exercise_id is required")
            self._json(200, self._with_conn(
                lambda c: exercise_history_feature.history(
                    c,
                    exercise_id,
                    limit=int(query.get("limit", ["5"])[0]),
                    offset=int(query.get("offset", ["0"])[0]),
                    on_or_before=query.get("on_or_before", [None])[0],
                    start=query.get("start", [None])[0],
                    end=query.get("end", [None])[0],
                    include_analytics=str(query.get("include_analytics", ["false"])[0]).lower()
                    in {"1", "true", "yes", "on"},
                )
            ))
        elif path == "/api/vbt/status":
            query = parse_qs(urlparse(self.path).query)
            day = query.get("date", [datetime.date.today().isoformat()])[0]
            try:
                datetime.date.fromisoformat(day)
            except ValueError as exc:
                raise ValueError("date must be YYYY-MM-DD") from exc
            self._json(200, self._with_conn(lambda c: self._vbt_status(c, day)))
        # --- derived state, cardio and body measurements ---
        return False

    def _dispatch_get_2(self, path: str) -> bool:
        """Dispatch one group of browser routes; True when a branch handled the path."""
        if path == "/api/state":
            self._json(200, self._with_conn(self._state))
        elif path == "/api/state/e1rm":
            # One lift's override ledger only; the Exercises dialog does not need the
            # calibration report that makes /api/state slow.
            query = parse_qs(urlparse(self.path).query)
            exercise_id = validation.exercise_id(
                (query.get("exercise_id") or [""])[0]
            )
            self._json(200, self._with_conn(
                lambda c: self._e1rm_overrides(c, exercise_id)
            ))
        elif path == "/api/cardio":
            self._error(410, "manual cardio logging was retired; use /api/cardio/summary")
        elif path == "/api/cardio/workouts":
            query = parse_qs(urlparse(self.path).query)
            limit = min(int(query.get("limit", ["50"])[0]), 200)
            self._json(200, self._with_conn(
                lambda c: self._recorded_workouts(c, limit)
            ))
        elif path == "/api/cardio/summary":
            query = parse_qs(urlparse(self.path).query)
            weeks = int(query.get("weeks", ["12"])[0])
            as_of = query.get("as_of", [None])[0]
            include_tiz = query.get("tiz", ["0"])[0] not in ("0", "", "false")
            include_patterns = query.get("patterns", ["0"])[0] not in ("0", "", "false")

            def _cardio_summary(c):
                payload = cardio_metrics.activity_summary(c, weeks=weeks, as_of=as_of)
                payload["assessment"] = self._longevity_assessment(
                    c, as_of,
                    include_tiz=include_tiz,
                    include_patterns=include_patterns,
                )
                return payload

            self._json(200, self._with_conn(_cardio_summary))
        elif path == "/api/breaks":
            self._json(200, self._with_conn(self._breaks))
        elif path == "/api/measurements":
            query = parse_qs(urlparse(self.path).query)
            self._json(200, self._with_conn(
                lambda c: self._measurements(c, query)
            ))
        # --- volume, fatigue, exposure and adherence analytics ---
        elif path == "/api/fatigue":
            day = parse_qs(urlparse(self.path).query).get("date", [None])[0]
            self._json(200, self._with_conn(
                lambda c: self._fatigue(c, day)
            ))
        elif path == "/api/continuity":
            day = parse_qs(urlparse(self.path).query).get("date", [None])[0]
            self._json(200, self._with_conn(
                lambda c: self._continuity(c, day)
            ))
        elif path == "/api/volume":
            query = parse_qs(urlparse(self.path).query, keep_blank_values=True)
            day = query.get("date", [None])[0]
            raw_weeks = query.get("weeks", ["4"])[0]
            if not raw_weeks.isdigit():
                raise ValueError("weeks must be an integer from 1 to 52")
            weeks = int(raw_weeks)
            if not 1 <= weeks <= 52:
                raise ValueError("weeks must be an integer from 1 to 52")
            accounting = query.get("accounting", [None])[0] or None
            self._json(200, self._with_conn(
                lambda c: self._volume(c, day, weeks, accounting)
            ))
        elif path == "/api/exposure":
            query = parse_qs(urlparse(self.path).query)
            day = query.get("date", [None])[0] or datetime.date.today().isoformat()
            self._json(200, self._with_conn(lambda c: self._exposure(c, day)))
        elif path == "/api/shadow":
            query = parse_qs(urlparse(self.path).query)
            day = query.get("date", [None])[0] or datetime.date.today().isoformat()
            window = query.get("window_days", [None])[0]
            self._json(200, self._with_conn(
                lambda c: shadow_report_feature.report(
                    c, day, window_days=None if window in (None, "") else int(window)
                ).as_dict()
            ))
        elif path == "/api/residual":
            query = parse_qs(urlparse(self.path).query)
            day = query.get("date", [None])[0] or datetime.date.today().isoformat()
            window = int(query.get("window_days", ["84"])[0])
            self._json(200, self._with_conn(
                lambda c: residual_feature.compute(
                    c, day, window_days=window
                ).as_dict()
            ))
        elif path == "/api/volume/budget":
            query = parse_qs(urlparse(self.path).query)
            day = query.get("date", [None])[0] or datetime.date.today().isoformat()
            self._json(200, self._with_conn(
                lambda c: volume_budget_mod.report(c, day)
            ))
        elif path == "/api/rep-velocity":
            query = parse_qs(urlparse(self.path).query)
            session_id = query.get("session", [None])[0]
            if not session_id:
                raise ValueError("session is required")
            self._json(200, self._with_conn(
                lambda c: rep_velocity.session_report(c, session_id)
            ))
        elif path == "/api/rep-velocity/analysis":
            query = parse_qs(urlparse(self.path).query)
            weeks = int(query.get("weeks", ["12"])[0])
            day = query.get("date", [None])[0]
            self._json(200, self._with_conn(
                lambda c: rep_velocity.analysis_report(c, on_date=day, weeks=weeks)
            ))
        return False

    def _dispatch_get_3(self, path: str) -> bool:
        """Dispatch one group of browser routes; True when a branch handled the path."""
        if path == "/api/adherence/analytics":
            query = parse_qs(urlparse(self.path).query)
            self._json(200, self._with_conn(
                lambda c: adherence_analytics.analytics(c, query)
            ))
        elif path == "/api/progress":
            query = parse_qs(urlparse(self.path).query)
            day = query.get("date", [None])[0]
            try:
                weeks = int(query.get("weeks", ["8"])[0])
            except (TypeError, ValueError) as exc:
                raise FieldError("weeks must be an integer from 1 to 52", {
                    "weeks": "must be an integer from 1 to 52",
                }) from exc
            if not 1 <= weeks <= 52:
                raise FieldError("weeks must be an integer from 1 to 52", {
                    "weeks": "must be an integer from 1 to 52",
                })
            def progress_payload(c):
                payload = progress_feature.dashboard(c, day, weeks=weeks)
                payload["weekly"] = weekly_feature.history(c, day or datetime.date.today().isoformat(), weeks=weeks)
                return payload
            self._json(200, self._with_conn(progress_payload))
        elif path == "/api/validation":
            query = parse_qs(urlparse(self.path).query)
            max_dates = int(query.get("max_dates", ["12"])[0])
            if not 1 <= max_dates <= 100:
                raise ValueError("max_dates must be between 1 and 100")
            self._json(200, self._with_conn(
                lambda c: {"text": retrospective_validation.report(c, max_dates=max_dates)}
            ))
        elif path == "/api/symptoms/attribution-options":
            query = parse_qs(urlparse(self.path).query)
            onset = query.get("onset", [None])[0]
            if not onset:
                raise ValueError("onset is required")
            timing = query.get("timing", ["pre_session"])[0]
            self._json(200, self._with_conn(
                lambda c: {"sessions": symptom_attribution.candidates(
                    c, onset_on=onset, timing=timing
                )}
            ))
        elif path == "/api/symptoms/history":
            query = parse_qs(urlparse(self.path).query)
            limit = int(query.get("limit", ["10"])[0])
            all_rows = query.get("all", ["0"])[0] in {"1", "true", "yes"}
            if limit < 1:
                raise ValueError("limit must be positive")
            self._json(200, self._with_conn(
                lambda c: self._symptom_history(c, limit=limit, all_rows=all_rows)
            ))
        # --- reviews, nudge and analysis status ---
        elif path == "/api/reviews":
            query = parse_qs(urlparse(self.path).query)
            day = query.get("date", [None])[0]
            self._json(200, self._with_conn(
                lambda c: reviews_feature.status(c, day or datetime.date.today().isoformat())
            ))
        elif path == "/api/hr-recovery":
            self._json(200, self._with_conn(lambda c: hr_recovery.report(c)))
        elif path == "/api/prospective":
            query = parse_qs(urlparse(self.path).query)
            weeks = int(query.get("weeks", ["8"])[0])
            day = query.get("date", [None])[0]
            self._json(200, self._with_conn(
                lambda c: prospective_feature.report(c, weeks=weeks, on_date=day)
            ))
        elif path == "/api/nudge":
            query = parse_qs(urlparse(self.path).query)
            day = query.get("date", [datetime.date.today().isoformat()])[0]
            rows = self._with_conn(lambda c: nudges_feature.visible(c, on_date=day))
            # The array is the contract; the scalar stays for clients that predate it.
            self._json(200, {
                "on_date": day,
                "nudge": rows[0] if rows else None,
                "nudges": rows,
            })
        elif path == "/api/analytics/status":
            self._json(200, self._with_conn(
                lambda c: analytics_status_snapshot(
                    c, {derived_core.CORE_SPEC.family: derived_core.spec()}
                )
            ))
        elif path == "/api/observations":
            query = parse_qs(urlparse(self.path).query)
            weeks = int(query.get("weeks", ["8"])[0])
            day = query.get("date", [datetime.date.today().isoformat()])[0]
            if not 1 <= weeks <= 52:
                raise ValueError("weeks must be between 1 and 52")
            self._json(200, self._with_conn(
                lambda c: observations_feature.analyse(c, as_of=day, weeks=weeks)
            ))
        elif path == "/api/form-trend":
            query = parse_qs(urlparse(self.path).query)
            self._json(200, self._with_conn(lambda c: form_assessment_feature.report(
                c,
                weeks=int(query.get("weeks", ["12"])[0]),
                on_date=query.get("date", [None])[0],
            )))
        elif path == "/api/form-evaluation":
            self._json(200, self._with_conn(
                lambda c: form_assessment_feature.followup(c)
            ))
        return False

    def _dispatch_get_4(self, path: str) -> bool:
        """Dispatch one group of browser routes; True when a branch handled the path."""
        if path == "/api/outcomes":
            query = parse_qs(urlparse(self.path).query)
            weeks = int(query.get("weeks", ["8"])[0])
            day = query.get("date", [None])[0]
            self._json(200, self._with_conn(
                lambda c: outcomes_feature.report(c, weeks=weeks, on_date=day)
            ))
        elif path == "/api/recovery-guard":
            query = parse_qs(urlparse(self.path).query)
            day = query.get("date", [None])[0] or datetime.date.today().isoformat()
            # Pass the profile-resolved guard so "recovery_guard.override" applies here
            # too, not just the config document status() would otherwise load itself.
            self._json(200, self._with_conn(
                lambda c: recovery_guard_feature.status(
                    c, day,
                    config=settings_profile.feature_settings(c, day).guard,
                ).as_dict()
            ))
        elif path == "/api/rir-distribution":
            query = parse_qs(urlparse(self.path).query)
            day = query.get("date", [None])[0] or datetime.date.today().isoformat()
            window = int(query.get("window_days", ["84"])[0])
            if not 7 <= window <= 365:
                raise ValueError("window_days must be between 7 and 365")
            self._json(200, self._with_conn(
                lambda c: rir_distribution_feature.report(c, day, window_days=window)
            ))
        elif path == "/api/substitution":
            query = parse_qs(urlparse(self.path).query)
            day = query.get("date", [datetime.date.today().isoformat()])[0]
            session_type = query.get("session_type", ["squat"])[0]
            if session_type not in templates.SESSION_TYPES:
                self._json(400, {"error": f"unknown session type {session_type!r}"})
            else:
                self._json(200, self._with_conn(
                    lambda c: fatigue_selection.suggest(c, day, session_type).as_dict()
                ))
        elif path == "/api/selection":
            query = parse_qs(urlparse(self.path).query)
            day = query.get("date", [datetime.date.today().isoformat()])[0]
            session_type = query.get("session_type", [None])[0]
            include_different = query.get("include_different", ["0"])[0] == "1"
            self._json(200, self._with_conn(
                lambda c: self._selection(c, day, session_type, include_different)
            ))
        # --- background job status, logs and options ---
        elif path.startswith("/api/programme/jobs/"):
            job_id = path.rsplit("/", 1)[-1]
            try:
                job = programme_job(job_id)
            except KeyError as exc:
                self._error(404, str(exc.args[0]))
            else:
                self._json(200, job)
        elif path.startswith("/api/resolver/preview/jobs/"):
            job_id = path.rsplit("/", 1)[-1]
            try:
                job = resolver_preview_job(job_id)
            except KeyError as exc:
                self._error(404, str(exc.args[0]))
            else:
                self._json(200, job)
        elif path.startswith("/api/prescribe/jobs/"):
            job_id = path.rsplit("/", 1)[-1]
            try:
                job = prescribe_job(job_id)
            except KeyError as exc:
                self._error(404, str(exc.args[0]))
            else:
                self._json(200, job)
        elif path == "/api/logs":
            query = parse_qs(urlparse(self.path).query)
            limit = max(1, min(500, int(query.get("limit", ["200"])[0])))
            with _LOG_LOCK:
                records = list(_LOG_BUFFER)[-limit:]
            self._json(200, {"logs": records})
        elif path == "/api/options":
            self._json(200, options_mod.canonical_options())
        # --- exercise catalogue, templates and docs ---
        elif path == "/api/patterns":
            self._json(200, pattern_admin.state())
        elif path == "/api/exercises/catalog":
            catalogue = demands_feature.load()
            payload = exercise_admin.catalog()
            payload["catalogue"] = exercise_add.choices()
            catalogue_rows = exercise_add.catalogue_rows()
            notes = self._with_conn(lambda c: exercise_notes.all_notes(c))
            for row in payload["entities"]:
                row["note"] = notes.get(row["id"], "")
                row["catalogue"] = catalogue_rows.get(row["id"], {
                    "tax": None, "collections": [], "load_basis": None, "inference": [],
                })
                row["demands"] = {
                    "rated": catalogue.in_scope_rated(row["id"]),
                    "dimensions": catalogue.profile(row["id"]),
                }
            payload["demand_catalogue"] = {
                "digest": catalogue.digest,
                "reviewed_on": catalogue.reviewed_on,
                "overlay": catalogue.overlay_path is not None,
                "in_scope": list(demands_feature.IN_SCOPE),
                # The browser can only cite an evidence id that already exists; sending the
                # inventory makes that constraint a dropdown instead of a blind text field.
                "evidence": [
                    {
                        "id": entry.evidence_id,
                        "citation": entry.citation,
                        "study_type": entry.study_type,
                        "confidence": entry.confidence,
                    }
                    for entry in sorted(
                        catalogue.evidence.values(), key=lambda item: item.evidence_id
                    )
                ],
            }
            self._json(200, payload)
        elif path.startswith("/api/exercises/") and path.endswith("/vbt-profile"):
            exercise_id = path[len("/api/exercises/"):-len("/vbt-profile")].strip("/")
            if not exercise_id:
                raise ValueError("exercise id is required")
            query = parse_qs(urlparse(self.path).query)
            rep_raw = (query.get("rep", [""])[0] or "").strip()
            rep_count = None
            if rep_raw:
                try:
                    rep_count = int(rep_raw)
                except ValueError as exc:
                    raise ValueError("rep must be an integer") from exc
                if not 1 <= rep_count <= 8:
                    raise ValueError("rep must be between 1 and 8")
            self._json(200, self._with_conn(
                lambda c: vbt_profile_feature.build_for(
                    c, exercise_id, rep_count=rep_count
                ).as_dict()
            ))
        elif path == "/api/exercises":
            self._json(200, [
                {"id": key, "display": str(value.get("display") or key),
                 "pattern": value.get("pattern"),
                 "time_based": bool(value.get("time_based", False))}
                for key, value in exercises.taxonomy().entities.items()
            ])
        elif path == "/api/templates":
            source = paths.session_types_yaml()
            doc = ROOT / "docs" / "technical" / "features" / "STRENGTH-PROGRAM-REVIEW.md"
            current = programme_summary.extract(doc.read_text(encoding="utf-8"))
            self._json(200, {
                "yaml": source.read_text(encoding="utf-8"),
                "path": str(source.relative_to(ROOT)),
                "docs": "docs/guides/SESSION-TEMPLATES.md",
                "summary_stale": current != programme_summary.render(),
                "docs_refreshing": _generated_docs_refreshing(),
            })
        # --- intelligence knowledge and narrative ---
        elif path == "/api/intelligence/knowledge/status":
            from strength_coach.intelligence.knowledge.allowlist import load_config as load_knowledge
            from strength_coach.intelligence.knowledge.index import status as knowledge_status
            config = load_knowledge()
            self._json(200, knowledge_status(config.index_path, config))
        elif path == "/api/intelligence/knowledge/settings":
            from strength_coach.intelligence.knowledge.allowlist import load_config as load_knowledge
            config = load_knowledge()
            self._json(200, self._retrieval_settings(config))
        elif path == "/api/docs":
            self._json(200, _docs())
        return False

    def _dispatch_get_5(self, path: str) -> bool:
        """Dispatch one group of browser routes; True when a branch handled the path."""
        if path.startswith("/api/docs/"):
            self._json(200, self._doc(path[len("/api/docs/"):]))
        elif path == "/api/panels":
            from strength_coach.web import search as ui_search
            self._json(200, ui_search.panels_index())
        elif path == "/api/search":
            query = parse_qs(urlparse(self.path).query)
            limit = max(1, min(50, int(query.get("limit", ["20"])[0] or 20)))
            from strength_coach.web import search as ui_search
            self._json(200, ui_search.search(query.get("q", [""])[0], limit=limit))
        elif path.startswith("/docs/"):
            self._doc_page(path[len("/docs/"):])
        elif path.startswith("/api/review/"):
            session = path[len("/api/review/"):]
            self._json(200, self._with_conn(lambda c: self._review_sheet(c, session)))
        elif path == "/api/illness":
            query = parse_qs(urlparse(self.path).query)
            day = query.get("date", [datetime.date.today().isoformat()])[0]
            self._json(200, self._with_conn(lambda c: {
                "state": illness_feature.state(c, day),
                "events": illness_feature.history(c, end=day),
            }))
        return False

    def _dispatch_post_0(self, path: str, body: dict) -> bool:
        """Dispatch one group of browser routes; True when a branch handled the path."""
        if path == "/api/import":
            self._json(200, self._with_conn(lambda c: self._import(c, body)))
        elif path == "/api/ios/devices/revoke":
            self._json(200, self._with_conn(
                lambda c: self._clear_paired_device(c, body)
            ))
        elif path == "/api/ios/plans/amend":
            try:
                result = self._with_conn(
                    lambda c: plan_amendments.amend_plan(c, body)
                )
            except plan_amendments.PlanAmendmentError as exc:
                raise RequestError(exc.status, exc.message, code=exc.code) from exc
            self._json(200, result)
        elif path == "/api/ios/plans/discard":
            issued_plan_id = body.get("issued_plan_id")
            if not isinstance(issued_plan_id, str) or not issued_plan_id.strip():
                raise FieldError("issued_plan_id is required", {"issued_plan_id": "required"})
            result = self._with_conn(
                lambda c: ios_workflow.discard_plan(
                    c, issued_plan_id.strip(), at_iso=ios_workflow.now_iso(),
                )
            )
            if result["outcome"] == "not_found":
                raise RequestError(404, "issued plan not found", code="plan_not_found")
            if result["outcome"] == "consumed":
                raise RequestError(
                    410, "issued plan has already been used", code="plan_consumed"
                )
            self._json(200, result)
        elif path == "/api/ios/plans/suggest":
            self._json(200, self._with_conn(
                lambda c: self._suggest_plan(c, body)
            ))
        elif path == "/api/deload/decision":
            try:
                result = self._with_conn(
                    lambda c: self._record_deload_decision(c, body)
                )
            except deload_feature.ScheduledDeloadDecisionError as exc:
                self._json(exc.status, {
                    "ok": False, "code": exc.code, "message": str(exc),
                })
            else:
                self._json(200, result)
        elif path == "/api/deload/postpone":
            try:
                result = self._with_conn(
                    lambda c: self._postpone_deload(c, body)
                )
            except deload_feature.ScheduledDeloadDecisionError as exc:
                self._json(exc.status, {
                    "ok": False, "code": exc.code, "message": str(exc),
                })
            else:
                self._json(200, result)
        elif path == "/api/workout/start":
            self._json(200, self._with_conn(lambda c: self._workout_start(c, body)))
        elif path.startswith("/api/workout/"):
            self._json(200, self._with_conn(lambda c: self._workout_action(c, path, body)))
        elif path.startswith("/api/history/") and path.endswith("/edit"):
            session_id = path[len("/api/history/"):-len("/edit")].strip("/")
            self._json(200, self._with_conn(
                lambda c: self._edit_history(c, session_id, body)
            ))
        elif path.startswith("/api/history/") and path.endswith("/void"):
            session_id = path[len("/api/history/"):-len("/void")].strip("/")
            self._json(200, self._with_conn(lambda c: history.void_session(
                c, session_id, reason=body.get("reason"),
                unvoid=bool(body.get("unvoid", False)),
            )))
        elif path.startswith("/api/history/") and path.endswith("/vbt"):
            session_id = path[len("/api/history/"):-len("/vbt")].strip("/")
            self._json(200, self._with_conn(lambda c: history.apply_vbt(
                c, session_id, body.get("sets") or [], reason=body.get("reason"),
            )))
        elif path == "/api/performance/relationships":
            self._json(200, self._add_relationship(body))
        elif path.startswith("/api/performance/relationships/"):
            parts = path.strip("/").split("/")
            if len(parts) != 5:
                raise ValueError("unknown relationship action")
            relationship_id, action = parts[3], parts[4]
            self._json(200, self._relationship_action(relationship_id, action, body))
        elif path == "/api/reviews":
            self._json(200, self._with_conn(lambda c: self._save_review_task(c, body)))
        elif path == "/api/prospective":
            query = parse_qs(urlparse(self.path).query)
            weeks = int(query.get("weeks", ["8"])[0])
            day = query.get("date", [None])[0]
            self._json(200, self._with_conn(
                lambda c: prospective_feature.report(c, weeks=weeks, on_date=day)
            ))
        elif path == "/api/form-trend":
            query = parse_qs(urlparse(self.path).query)
            self._json(200, self._with_conn(lambda c: form_assessment_feature.report(
                c,
                weeks=int(query.get("weeks", ["12"])[0]),
                on_date=query.get("date", [None])[0],
            )))
        elif path == "/api/outcomes":
            query = parse_qs(urlparse(self.path).query)
            weeks = int(query.get("weeks", ["8"])[0])
            day = query.get("date", [None])[0]
            self._json(200, self._with_conn(
                lambda c: outcomes_feature.report(c, weeks=weeks, on_date=day)
            ))
        elif path == "/api/settings/ios":
            self._json(200, self._save_ios_settings(body))
        return False

    def _dispatch_post_1(self, path: str, body: dict) -> bool:
        """Dispatch one group of browser routes; True when a branch handled the path."""
        if path == "/api/settings/llm":
            self._json(200, self._save_llm_settings(body))
        elif path == "/api/settings/drop":
            self._json(200, self._with_conn(lambda c: self._save_drop_settings(c, body)))
        elif path == "/api/settings/volume":
            self._json(200, self._with_conn(lambda c: self._save_volume_settings(c, body)))
        elif path == "/api/settings/profile":
            self._json(200, self._with_conn(lambda c: self._save_settings_profile(c, body)))
        elif path == "/api/resolver/policy":
            try:
                self._json(200, resolver_admin.save_policy(str(body.get("yaml") or "")))
            except resolver_policy.ResolverPolicyError as exc:
                raise FieldError(str(exc), {"policy": str(exc)}) from exc
        elif path == "/api/patterns":
            try:
                updates = body.get("patterns") or {}
                if not isinstance(updates, dict):
                    raise ValueError("patterns must be an object")
                self._json(200, pattern_admin.save(updates))
            except Exception as exc:
                raise FieldError(str(exc), {"patterns": str(exc)}) from exc
        elif path == "/api/resolver/policy/restore":
            try:
                self._json(200, resolver_admin.restore_latest())
            except resolver_policy.ResolverPolicyError as exc:
                raise FieldError(str(exc), {"policy": str(exc)}) from exc
        elif path == "/api/resolver/dwell":
            self._json(200, self._with_conn(lambda c: self._save_resolver_dwell(c, body)))
        elif path == "/api/resolver/preview/jobs":
            job = start_resolver_preview_job(self.db_path, body)
            self._json(202, job)
        elif path == "/api/prescribe/jobs":
            job = start_prescribe_job(self.db_path, body)
            self._json(202, job)
        elif path == "/api/resolver/preview":
            self._json(200, self._with_conn(lambda c: self._resolver_preview(c, body)))
        elif path.startswith("/api/modalities/"):
            module_id = path.rsplit("/", 1)[-1]
            self._json(200, self._with_conn(
                lambda c: self._save_modality(c, module_id, body)
            ))
        elif path == "/api/settings/llm/test":
            self._json(200, self._test_llm())
        # --- intelligence narration, review and chat ---
        elif path == "/api/intelligence/narrate":
            self._json(200, self._with_conn(lambda c: self._narrate(c, body)))
        elif path == "/api/intelligence/review":
            self._json(200, self._with_conn(lambda c: self._review(c, body)))
        elif path == "/api/intelligence/review/chat":
            self._json(200, self._with_conn(lambda c: self._review_chat(c, body)))
        elif path == "/api/intelligence/chat":
            self._json(200, self._with_conn(lambda c: self._chat(c, body)))
        return False

    def _dispatch_post_2(self, path: str, body: dict) -> bool:
        """Dispatch one group of browser routes; True when a branch handled the path."""
        if path.startswith("/api/scheduler/jobs/"):
            parts = path[len("/api/scheduler/jobs/"):].split("/")
            if len(parts) == 2 and parts[0] and parts[1] == "schedule":
                self._json(200, self._with_conn(
                    lambda c: scheduler_admin.set_schedule(
                        c, parts[0], str(body.get("time") or "")
                    )
                ))
            elif len(parts) == 2 and parts[0] and parts[1] == "run":
                self._json(200, self._with_conn(
                    lambda c: scheduler_admin.run_now(c, parts[0])
                ))
            elif len(parts) == 2 and parts[0] and parts[1] == "enabled":
                self._json(200, self._with_conn(
                    lambda c: scheduler_admin.set_enabled(c, parts[0], body.get("enabled"))
                ))
            else:
                self._error(404, "not found")
        elif path == "/api/intelligence/locate":
            self._json(200, self._with_conn(lambda c: self._locate(c, body)))
        elif path == "/api/intelligence/explain":
            self._json(200, self._with_conn(lambda c: self._explain(c, body)))
        elif path == "/api/intelligence/knowledge/settings":
            from strength_coach.intelligence.knowledge.allowlist import (
                KnowledgeConfigError,
                save_retrieval_settings,
            )
            try:
                config = save_retrieval_settings(
                    cast(Any, body.get("top_k")),
                    cast(Any, body.get("max_context_chars")),
                    cast(Any, body.get("max_answer_words")),
                )
            except (TypeError, ValueError, KnowledgeConfigError) as exc:
                raise FieldError(str(exc), {"settings": str(exc)}) from exc
            self._json(200, self._retrieval_settings(config))
        # --- programme, illness, cardio and measurements ---
        elif path == "/api/prescribe":
            self._json(200, self._with_conn(lambda c: self._prescribe(c, body)))
        elif path == "/api/illness":
            self._json(200, self._with_conn(lambda c: self._set_illness(c, body)))
        elif path == "/api/programme/key":
            self._json(200, {"cache_key": self._with_conn(
                lambda c: programme_cache_key(c, body)
            )})
        elif path == "/api/programme/jobs":
            job = start_programme_job(self.db_path, body)
            self._json(202, job)
        elif path == "/api/programme":
            self._json(200, self._with_conn(lambda c: self._programme(c, body)))
        elif path == "/api/cardio":
            self._error(410, "manual cardio logging was retired; use /api/cardio/visibility")
        elif path == "/api/cardio/visibility":
            self._json(200, self._with_conn(
                lambda c: self._set_workout_visibility(c, body)
            ))
        elif path == "/api/measurements":
            self._json(200, self._with_conn(
                lambda c: self._save_measurement(c, body)
            ))
        elif path == "/api/continuity/settings":
            value = _truth(body.get("allow_relax_fixed"))
            cfg = continuity_calibration.save_allow_relax_fixed(value)
            self._json(200, {"allow_relax_fixed": cfg.allow_relax_fixed})
        # --- templates, exercises and stored state ---
        elif path == "/api/templates/restore":
            backups = sorted(TEMPLATE_BACKUPS.glob("session-types-*.yaml"))
            if not backups:
                raise ValueError("no template backup is available")
            text = backups[-1].read_text(encoding="utf-8")
            _validate_template_text(text)
            _write_template(text)
            templates._parse_session_template.cache_clear()
            _schedule_generated_doc_refresh()
            self._json(200, {"ok": True, "restored": backups[-1].name})
        elif path == "/api/templates/summary":
            doc = ROOT / "docs" / "technical" / "features" / "STRENGTH-PROGRAM-REVIEW.md"
            with config_write.CONFIG_WRITE_LOCK:
                original = doc.read_text(encoding="utf-8")
                config_write.atomic_write_text(
                    doc, programme_summary.replace(original, programme_summary.render()),
                )
            self._json(200, {"ok": True})
        elif path == "/api/templates":
            text = str(body.get("yaml") or "")
            if not text.strip():
                raise ValueError("template YAML is empty")
            raw = _validate_template_text(text)
            taxonomy = exercises.taxonomy()
            known = set(taxonomy.entities)
            unknown = sorted({
                str(slot.get("default_exercise"))
                for block in (raw.get("session_types") or {}).values()
                for slot in ((block or {}).get("prescription") or {}).get("slots") or []
                if slot.get("default_exercise")
                and str(slot.get("default_exercise")) not in known
            })
            if unknown:
                raise ValueError("unknown default exercise ids: " + ", ".join(unknown))
            _write_template(text)
            templates._parse_session_template.cache_clear()
            _schedule_generated_doc_refresh()
            self._json(200, {"ok": True, "path": str(paths.session_types_yaml().relative_to(ROOT))})
        elif path == "/api/exercises/demands":
            self._json(200, self._rate_demand(body))
        return False

    def _dispatch_post_3(self, path: str, body: dict) -> bool:
        """Dispatch one group of browser routes; True when a branch handled the path."""
        if path == "/api/database/export":
            self._json(201, database_transfer.create_export(self.db_path))
            return True
        if path == "/api/database/restore/confirm":
            token = body.get("token")
            if not isinstance(token, str) or not token:
                raise FieldError("token is required", {"token": "required"})
            self._json(202, database_transfer.confirm_restore(
                self.db_path, token, controller=self._database_controller(),
            ))
            return True
        if path == "/api/database/restore/cancel":
            token = body.get("token")
            if not isinstance(token, str) or not token:
                raise FieldError("token is required", {"token": "required"})
            self._json(200, database_transfer.cancel_restore(self.db_path, token))
            return True
        if path == "/api/catalogue/comparability":
            raw_pair = body.get("pair")
            if not isinstance(raw_pair, list) or len(raw_pair) != 2:
                raise FieldError(
                    "pair must contain exactly two exercise ids", {"pair": "two ids"}
                )
            try:
                exercise_add.set_comparability_pair(
                    str(body.get("class") or ""),
                    str(raw_pair[0]), str(raw_pair[1]),
                    remove=bool(body.get("remove")), regenerate=True,
                )
            except ValueError as exc:
                raise FieldError(str(exc), {"pair": str(exc)}) from exc
            _schedule_generated_doc_refresh()
            self._json(200, {"ok": True, "catalogue": exercise_add.choices()})
            return True
        if path == "/api/exercises":
            entity_id = str(body.get("id") or "").strip()
            props = body.get("props") or {}
            if isinstance(props, dict):
                # Notes live in exercise_note, never in the taxonomy.
                props = {key: value for key, value in props.items() if key != "note"}
            note_present = "note" in body
            note = None
            if note_present:
                try:
                    note = exercise_notes.normalize_note(body.get("note"))
                except ValueError as exc:
                    raise FieldError(str(exc), {"note": str(exc)}) from exc
            roles = props.get("day_roles") or []
            invalid = sorted(set(map(str, roles)) - set(templates.SESSION_TYPES))
            if invalid:
                raise ValueError(
                    "day_roles must be canonical session types: "
                    + ", ".join(templates.SESSION_TYPES)
                )
            taxonomy_path = paths.taxonomy_yaml()
            before = taxonomy_path.read_bytes() if taxonomy_path.exists() else b""
            catalogue = body.get("catalogue")
            is_new = entity_id not in exercises.taxonomy().entities
            try:
                if catalogue is not None:
                    if not isinstance(catalogue, dict):
                        raise ValueError("catalogue must be an object")
                    if "collections" in catalogue:
                        raise ValueError(
                            "collection membership is derived from pattern and "
                            "session_roles; catalogue.collections is not editable"
                        )
                    inference = catalogue.get("inference") or []
                    if not isinstance(inference, list):
                        raise ValueError("catalogue.inference must be a list")
                    if is_new:
                        payload = exercise_add.add(
                            entity_id, props,
                            tax=catalogue.get("tax") or None,
                            load_basis=catalogue.get("load_basis") or None,
                            inference=[str(item) for item in inference],
                            regenerate=True,
                        )
                    else:
                        kwargs: dict[str, Any] = {}
                        if "tax" in catalogue:
                            kwargs["tax"] = catalogue.get("tax") or None
                        if "load_basis" in catalogue:
                            kwargs["load_basis"] = catalogue.get("load_basis") or None
                        if "inference" in catalogue:
                            kwargs["inference"] = inference
                        payload = exercise_add.update(
                            entity_id, props, regenerate=True, **kwargs,
                        )
                else:
                    payload = exercise_admin.save(entity_id, props)
            except ValueError as exc:
                raise FieldError(str(exc), _exercise_fields(str(exc))) from exc
            if before != taxonomy_path.read_bytes() or catalogue is not None:
                _schedule_generated_doc_refresh()
            if note_present:
                try:
                    self._with_conn(lambda c: exercise_notes.set_note(
                        c, entity_id, note
                    ))
                except LookupError as exc:
                    raise FieldError(str(exc), {"id": str(exc)}) from exc
                for row in payload["entities"]:
                    if row["id"] == entity_id:
                        row["note"] = note
            self._json(200, payload)
        elif path == "/api/state/profile":
            self._json(200, self._with_conn(lambda c: self._save_profile(c, body)))
        elif path == "/api/state/constraint":
            self._json(200, self._with_conn(lambda c: self._save_constraint(c, body)))
        elif path == "/api/state/constraint/retire":
            self._json(200, self._with_conn(lambda c: self._retire_constraint(c, body)))
        elif path == "/api/state/suitability":
            self._json(200, self._with_conn(lambda c: self._save_suitability(c, body)))
        elif path == "/api/state/e1rm":
            self._json(200, self._with_conn(lambda c: self._save_e1rm(c, body)))
        elif path == "/api/state/e1rm/withdraw":
            self._json(200, self._with_conn(lambda c: self._withdraw_e1rm(c, body)))
        elif path == "/api/state/symptom":
            self._json(200, self._with_conn(lambda c: self._save_symptom(c, body)))
        elif path == "/api/state/block":
            self._json(200, self._with_conn(lambda c: self._save_block(c, body)))
        elif path == "/api/state/break":
            self._json(200, self._with_conn(lambda c: self._save_break(c, body)))
        elif path == "/api/state/break/cancel":
            self._json(200, self._with_conn(lambda c: self._cancel_break(c, body)))
        elif path == "/api/nudge":
            day = str(body.get("date") or datetime.date.today().isoformat())

            def decide(c):
                rows = nudges_feature.decide(
                    c, key=str(body.get("key") or ""),
                    action=str(body.get("action") or ""),
                    on_date=day, evidence_id=body.get("evidence_id"),
                )
                return {
                    "nudge": rows[0] if rows else None,
                    "nudges": rows,
                }

            self._json(200, self._with_conn(decide))
        return False

    def _serve_file(self, path: Path, content_type: str) -> None:
        if not path.is_file():
            self._error(404, "not found")
            return
        self._send(200, path.read_bytes(), content_type)

    def _settings(self, conn=None) -> dict:
        if conn is None:
            drop = volume_settings.load_drop()
        else:
            day = datetime.date.today().isoformat()
            state = settings_profile.state(conn, day)
            budget = state["budget"]
            drop = {
                "enabled": bool(budget.get("drop_enabled")),
                "competition_confirm_days": budget.get("drop_competition_confirm_days"),
                "max_slots_per_group": budget.get("drop_max_slots_per_group"),
                "technique_minutes": budget.get("drop_technique_minutes"),
                "tolerance": budget.get("tolerance"),
                "high_band": budget.get("high_band"),
                "slots": budget.get("drop_slots") or {},
                "source": "profile" if state.get("profile_id") is not None
                else volume_settings.source(),
            }
        defaults = settings_registry.snapshot()
        return {
            "llm": describe(),
            "llm_config_path": str(config_path()),
            "database": str(self.db_path or db.default_db_path()),
            "version": __version__,
            "providers": list(PROVIDERS),
            "drop": drop,
            "registry": [
                {
                    "key": setting.key, "group": setting.group,
                    "label": setting.label, "kind": setting.kind,
                    "default": settings_registry.default_for(setting, defaults), "source": setting.source,
                    "classification": setting.classification,
                    "description": setting.description,
                    "minimum": setting.minimum, "maximum": setting.maximum,
                    "choices": list(setting.choices),
                }
                for setting in settings_registry.SETTINGS
            ],
            "local_only": True,
        }

    def _drop_confirmation_window(self, conn, day: str) -> dict:
        """The single server-side answer for whether the Prescribe checkbox applies."""
        return plan_requests.drop_confirmation_window(conn, day)

    def _volume_settings(self, conn, day: str) -> dict:
        cfg = volume_budget_mod.BudgetConfig.load(conn=conn, on_date=day)
        state = settings_profile.state(conn, day)
        policy = {
            key: value for key, value in state["resolved"].items()
            if key.startswith("volume.")
        }
        policy_overrides = {
            key: value for key, value in state["overrides"].items()
            if key.startswith("volume.")
        }
        definitions = settings_registry.BY_KEY
        athlete = dict(queries.athlete_profile(conn, as_of=day) or {})
        overlay = paths.config_dir("volume.v1.yaml").with_name("volume.local.yaml")
        budget_overrides = settings_profile.budget_overrides(conn, day)
        if budget_overrides or policy_overrides:
            source = "profile"
        elif overlay.is_file():
            source = "local overlay"
        else:
            source = "config"
        # The profile can switch the accounting column, and the band must follow it: a band
        # derived from the hard column sits below the effective target it is meant to bound.
        accounting = str(
            state["resolved"].get("volume.ledger.set_accounting") or cfg.set_accounting
        )
        warnings = []
        if overlay.is_file():
            warnings.append(
                "config/volume.local.yaml is present. Profile values override it, but it still "
                "supplies any values the profile does not set."
            )
        sessions_per_week = max(1, int(athlete.get("sessions_per_week_target") or 3))
        reach = volume_budget_mod.feasibility(
            cfg.targets_for(accounting), cfg, current_frequency=sessions_per_week
        )
        if not reach["reachable"]:
            target_total = cfg.total_for(accounting)
            cap = int(cfg.session_cap_total)
            warnings.append(
                f"Session cap {cap} x {sessions_per_week} sessions/week = "
                f"{cap * sessions_per_week} sets, below the {round(target_total, 1)}-set "
                f"{accounting} weekly target. Reaching it needs {reach['min_sessions']} "
                f"sessions/week or a cap of {math.ceil(target_total / sessions_per_week)}."
            )
        return {
            "date": day,
            "source": source,
            "accounting": accounting,
            "budget": cfg.as_config_dict(),
            "policy": policy,
            "policy_help": {
                key: definitions[key].description for key in policy if key in definitions
            },
            "policy_overrides": policy_overrides,
            "athlete": {
                "volume_budget_enabled": bool(athlete.get("volume_budget_enabled", 0)),
                "main_lift_policy": str(athlete.get("main_lift_policy") or "preserve"),
                "sessions_per_week_target": athlete.get("sessions_per_week_target"),
                "max_session_minutes": athlete.get("max_session_minutes"),
            },
            "profile": {
                "profile_id": state.get("profile_id"),
                "effective_from": state.get("effective_from"),
                "reason": state.get("reason"),
            },
            "high_band": cfg.high_band(accounting),
            "has_local_overlay": overlay.is_file(),
            "warnings": warnings,
        }

    @staticmethod
    def _merge_volume_budget(base: dict, patch: dict) -> None:
        for key, value in patch.items():
            if isinstance(value, dict) and isinstance(base.get(key), dict):
                Handler._merge_volume_budget(base[key], value)
            else:
                base[key] = value

    @staticmethod
    def _volume_mapping_changed(current, candidate) -> bool:
        left = {str(key): float(value) for key, value in (current or {}).items()}
        right = {str(key): float(value) for key, value in (candidate or {}).items()}
        return left.keys() != right.keys() or any(
            abs(left[key] - right[key]) > 1e-9 for key in left
        )

    @classmethod
    def _volume_high_impact_changes(
        cls, current_cfg, candidate_cfg, current_policy: dict, candidate_policy: dict
    ) -> list[str]:
        changes = []
        if cls._volume_mapping_changed(
            current_cfg.weekly_target, candidate_cfg.weekly_target
        ):
            changes.append("weekly targets")
        if cls._volume_mapping_changed(
            current_cfg.weekly_target_effective, candidate_cfg.weekly_target_effective
        ):
            changes.append("effective weekly targets")
        if int(current_cfg.session_cap_total) != int(candidate_cfg.session_cap_total):
            changes.append("session cap")
        if cls._volume_mapping_changed(
            current_cfg.session_cap_pattern, candidate_cfg.session_cap_pattern
        ):
            changes.append("per-pattern session caps")
        if bool(current_policy.get("volume.apply_mrv_cap")) != bool(
            candidate_policy.get("volume.apply_mrv_cap")
        ):
            changes.append("MRV cap")
        current_landmarks = {
            key: value for key, value in current_policy.items()
            if key.startswith("volume.landmarks.")
        }
        candidate_landmarks = {
            key: value for key, value in candidate_policy.items()
            if key.startswith("volume.landmarks.")
        }
        if cls._volume_mapping_changed(current_landmarks, candidate_landmarks):
            changes.append("volume landmarks")
        return changes

    def _save_volume_settings(self, conn, body: dict) -> dict:
        day = str(body.get("effective_from") or datetime.date.today().isoformat())
        try:
            datetime.date.fromisoformat(day)
        except ValueError as exc:
            raise FieldError("effective date must be YYYY-MM-DD", {"effective_from": str(exc)}) from exc
        budget_patch = body.get("budget") or {}
        policy_patch = body.get("policy") or {}
        if not isinstance(budget_patch, dict):
            raise FieldError("budget must be an object", {"budget": "must be an object"})
        # Totals are derived from the target rows; old clients may still send them.
        budget_patch.pop("weekly_total", None)
        budget_patch.pop("weekly_total_effective", None)
        if not isinstance(policy_patch, dict):
            raise FieldError("policy must be an object", {"policy": "must be an object"})
        definitions = settings_registry.BY_KEY
        unknown = [
            key for key in policy_patch
            if key not in definitions or not str(key).startswith("volume.")
        ]
        if unknown:
            raise FieldError(
                f"unknown volume setting(s): {', '.join(sorted(unknown))}",
                {"policy": f"unknown: {', '.join(sorted(unknown))}"},
            )
        reason = str(body.get("reason") or "").strip()
        if not reason:
            raise FieldError("a reason is required for a volume settings change", {"reason": "required"})

        current_cfg = volume_budget_mod.BudgetConfig.load(conn=conn, on_date=day)
        current_budget_overrides = settings_profile.budget_overrides(conn, day)
        merged_budget_overrides = copy.deepcopy(current_budget_overrides)
        self._merge_volume_budget(merged_budget_overrides, budget_patch)
        candidate_budget = copy.deepcopy(current_cfg.as_config_dict())
        self._merge_volume_budget(candidate_budget, budget_patch)
        candidate_cfg = volume_budget_mod.BudgetConfig.load(profile_budget=candidate_budget)
        state = settings_profile.state(conn, day)
        current_policy = {
            key: value for key, value in state["resolved"].items()
            if key.startswith("volume.")
        }
        candidate_policy = {**current_policy, **policy_patch}
        changes = self._volume_high_impact_changes(
            current_cfg, candidate_cfg, current_policy, candidate_policy
        )
        confirm = str(body.get("confirm_text") or "").strip().upper()
        if changes and confirm != "VOLUME":
            raise FieldError(
                f"type VOLUME to confirm changes to {', '.join(changes)}",
                {"confirm_text": "type VOLUME"},
            )
        set_values = dict(policy_patch)
        if merged_budget_overrides:
            set_values["budget"] = merged_budget_overrides
        try:
            settings_profile.save(
                conn,
                set_values=set_values,
                effective_from=day,
                guard_confirmed=True,
                reason=reason,
            )
        except ValueError as exc:
            text = str(exc)
            field = "reason" if "reason" in text else "budget" if "budget" in text else "policy"
            raise FieldError(text, {field: text}) from exc
        return self._volume_settings(conn, day)

    def _save_settings_profile(self, conn, body: dict) -> dict:
        try:
            return settings_profile.save(
                conn,
                set_values=body.get("set") or {},
                unset=list(body.get("unset") or []),
                reset=_truth(body.get("reset")),
                effective_from=str(body.get("effective_from") or datetime.date.today().isoformat()),
                guard_confirmed=_truth(body.get("guard_confirmed")),
                reason=(str(body.get("reason")) if body.get("reason") else None),
                resolver_enable_confirmed=_truth(
                    body.get("resolver_enable_confirmed")
                ),
            )
        except ValueError as exc:
            text = str(exc)
            if "resolver.enabled requires explicit confirmation" in text:
                field = "resolver_enable_confirmed"
            elif "guarded settings require confirmation" in text:
                field = "guard_confirmed"
            elif "guarded settings require a reason" in text:
                field = "reason"
            else:
                candidates = list((body.get("set") or {}).keys())
                field = next((key for key in candidates if str(key) in text), "settings")
            raise FieldError(text, {field: text}) from exc

    def _save_modality(self, conn, module_id: str, body: dict) -> dict:
        try:
            return modalities.update(
                conn, module_id,
                enabled=(_truth(body.get("enabled")) if "enabled" in body else None),
                factors=body.get("factors") or {},
                guard_confirmed=_truth(body.get("guard_confirmed")),
                reason=(str(body.get("reason")) if body.get("reason") else None),
                effective_from=str(body.get("effective_from") or datetime.date.today().isoformat()),
            )
        except ValueError as exc:
            text = str(exc)
            if "confirmation" in text:
                field = "guard_confirmed"
            elif "reason" in text:
                field = "reason"
            elif "factor" in text:
                field = "factors"
            else:
                field = "settings"
            raise FieldError(text, {field: text}) from exc

    def _save_drop_settings(self, conn, body: dict) -> dict:
        day = datetime.date.today().isoformat()
        current = settings_profile.budget_overrides(conn, day)
        drop = dict(current.get("drop") or {})
        for field, low, high in (
            ("competition_confirm_days", 0, 28),
            ("max_slots_per_group", 1, 4),
            ("technique_minutes", 1, 120),
        ):
            if field in body:
                try:
                    value = int(body[field])
                except (TypeError, ValueError) as exc:
                    raise FieldError(f"{field} must be an integer", {field: "must be an integer"}) from exc
                if not low <= value <= high:
                    raise FieldError(
                        f"{field} must be between {low} and {high}",
                        {field: f"must be between {low} and {high}"},
                    )
                drop[field] = value
        if "slots" in body:
            if not isinstance(body["slots"], dict):
                raise FieldError("slots must be a JSON object", {"slots": "must be an object"})
            drop["slots"] = body["slots"]
        if "enabled" in body:
            drop["enabled"] = _truth(body["enabled"])
        budget = dict(current)
        budget["drop"] = drop
        if "tolerance" in body:
            try:
                tolerance = float(body["tolerance"])
            except (TypeError, ValueError) as exc:
                raise FieldError("tolerance must be a number", {"tolerance": "must be a number"}) from exc
            if not 0 <= tolerance <= 1:
                raise FieldError("tolerance must be between 0 and 1", {"tolerance": "must be 0-1"})
            budget["tolerance"] = tolerance
        settings_profile.save(
            conn, set_values={"budget": budget}, effective_from=day,
        )
        return self._settings(conn)

    def _save_ios_settings(self, body: dict) -> dict:
        values = body.get("values") if isinstance(body.get("values"), dict) else body
        try:
            return ios_config.save_config(cast(dict[str, Any], values))
        except ios_config.IOSConfigError as exc:
            message = str(exc)
            field = next(
                (key for key in ios_config.FIELDS if key in message),
                "settings",
            )
            raise FieldError(message, {field: message}) from exc

    def _explain(self, conn, body: dict) -> dict:
        import dataclasses
        import hashlib

        from strength_coach.intelligence.knowledge.allowlist import load_config as load_knowledge
        from strength_coach.intelligence.knowledge.explain import run_explain
        from strength_coach.intelligence.knowledge.index import status as knowledge_status
        from strength_coach.intelligence.model import NarrativeBudgetError, ensure_daily_budget
        from strength_coach.trace.run import RunTrace

        question = str(body.get("question") or "").strip()
        if not question:
            raise FieldError("question is required", {"question": "ask a system question"})
        if len(question) > 2000:
            raise FieldError("question is too long", {"question": "max 2000 characters"})
        knowledge = load_knowledge()
        state = knowledge_status(knowledge.index_path)
        if not state.get("exists") or not state.get("chunks"):
            raise RequestError(503, "knowledge index is not ready")
        settings = load_settings()
        if not settings.enabled:
            raise ValueError("LLM is disabled or incomplete; configure it in Settings")
        client = build_client(settings)
        try:
            ensure_daily_budget(conn, settings.daily_tokens)
        except NarrativeBudgetError as exc:
            raise ValueError(str(exc)) from exc
        question_hash = hashlib.sha256(question.encode("utf-8")).hexdigest()
        trace = RunTrace.start(
            conn,
            input_hash=question_hash,
            llm_model=client.model,
        )
        trace.event("input", {"question_sha256": question_hash, "chars": len(question)})
        try:
            result = run_explain(knowledge, client, question)
        except Exception:
            trace.finish(status="llm_failed")
            conn.commit()
            raise
        trace.event("feature", {
            "sources": [chunk.path for chunk in result.chunks],
            "citations": len(result.citations),
            "grounded": result.grounded,
        })
        trace.add_tokens(result.tokens or 0)
        trace.finish(status="ok")
        conn.commit()
        return {
            "answer": result.answer,
            "citations": [dataclasses.asdict(citation) for citation in result.citations],
            "warnings": list(result.warnings),
            "grounded": result.grounded,
            "sources": [chunk.path for chunk in result.chunks],
            "tokens": result.tokens,
            "model": client.model,
            "index_commit": (
                cast(dict[str, Any], state.get("meta") or {})
            ).get("commit:backend"),
        }

    def _clean_chat_messages(self, body: dict) -> list[dict]:
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages or len(messages) > 20:
            raise FieldError("messages must be one to twenty turns", {"messages": "1-20 turns"})
        clean = []
        for message in messages:
            if not isinstance(message, dict):
                raise FieldError("each message must be an object", {"messages": "object"})
            role = message.get("role")
            content = message.get("content")
            if role not in {"user", "assistant"} or not isinstance(content, str) or not content.strip():
                raise FieldError("each message needs a user/assistant role and text", {"messages": "invalid"})
            if len(content) > 4000:
                raise FieldError("a message is too long", {"messages": "max 4000 characters"})
            clean.append({"role": role, "content": content.strip()})
        # Keep context bounded; the UI may hold 20 turns but only the recent window is sent.
        return clean[-10:]

    def _suggest_plan(self, conn, body: dict) -> dict:
        """Ask the configured LLM for a schema-checked plan proposal, without writing."""
        import hashlib

        from strength_coach.intelligence.model import ensure_daily_budget
        from strength_coach.intelligence.model.plan_suggestion import (
            PlanSuggestionError,
            run_plan_suggestion,
        )
        from strength_coach.trace.run import RunTrace

        issued_plan_id = body.get("issued_plan_id")
        if not isinstance(issued_plan_id, str) or not issued_plan_id.strip():
            raise FieldError("issued_plan_id is required", {"issued_plan_id": "required"})
        if not _truth(body.get("health_consent")):
            raise FieldError(
                "consent is required before sending plan and constraint facts to the model",
                {"health_consent": "explicit consent is required"},
            )
        clean = self._clean_chat_messages(body)
        try:
            facts = plan_amendments.suggestion_facts(conn, issued_plan_id.strip())
        except plan_amendments.PlanAmendmentError as exc:
            raise RequestError(exc.status, exc.message, code=exc.code) from exc
        settings = load_settings()
        if not settings.enabled:
            raise ValueError("LLM is disabled or incomplete; configure it in Settings")
        client = build_client(settings)
        try:
            ensure_daily_budget(conn, settings.daily_tokens)
        except Exception as exc:
            raise ValueError(str(exc)) from exc
        trace = RunTrace.start(
            conn,
            input_hash=hashlib.sha256(
                json.dumps(
                    {"issued_plan_id": issued_plan_id.strip(), "messages": clean},
                    sort_keys=True,
                ).encode("utf-8")
            ).hexdigest(),
            llm_model=client.model,
        )
        trace.event(
            "input",
            {"issued_plan_id": issued_plan_id.strip(), "turns": len(clean)},
        )
        try:
            result = run_plan_suggestion(client, facts=facts, messages=clean)
        except PlanSuggestionError:
            trace.finish(status="llm_failed")
            conn.commit()
            raise
        except Exception:
            trace.finish(status="llm_failed")
            conn.commit()
            raise
        trace.event(
            "llm_output",
            {"model": result.get("model"), "status": "ok", "tokens": result.get("tokens")},
        )
        trace.add_tokens(int(result.get("tokens") or 0))
        if not result["operations"]:
            trace.finish(status="ok")
            conn.commit()
            return {
                "reply": result["reply"],
                "operations": [],
                "proposal": None,
                "warnings": [],
                "model": result.get("model"),
                "tokens": result.get("tokens"),
            }
        try:
            proposal = plan_amendments.preview_amendment(
                conn,
                issued_plan_id=issued_plan_id.strip(),
                operations=result["operations"],
            )
        except plan_amendments.PlanAmendmentError as exc:
            trace.event("validation", {"ok": False, "code": exc.code})
            trace.finish(status="ok")
            conn.commit()
            return {
                "reply": result["reply"],
                "operations": result["operations"],
                "proposal": None,
                "warnings": [exc.message],
                "error_code": exc.code,
                "model": result.get("model"),
                "tokens": result.get("tokens"),
            }
        trace.finish(status="ok")
        conn.commit()
        return {
            "reply": result["reply"],
            "operations": result["operations"],
            "proposal": proposal,
            "warnings": proposal.get("warnings", []),
            "model": result.get("model"),
            "tokens": result.get("tokens"),
        }

    def _chat(self, conn, body: dict) -> dict:
        import hashlib

        from strength_coach.intelligence.config import load_config
        from strength_coach.intelligence.model import ensure_daily_budget, run_chat
        from strength_coach.intelligence.service import IntelligenceService
        from strength_coach.trace.run import RunTrace

        clean = self._clean_chat_messages(body)

        settings = load_settings()
        if not settings.enabled:
            raise ValueError("LLM is disabled or incomplete; configure it in Settings")
        client = build_client(settings)
        try:
            ensure_daily_budget(conn, settings.daily_tokens)
        except Exception as exc:
            raise ValueError(str(exc)) from exc
        service = IntelligenceService(conn, config=load_config())
        trace = RunTrace.start(
            conn,
            input_hash=hashlib.sha256(json.dumps(clean, sort_keys=True).encode("utf-8")).hexdigest(),
            llm_model=client.model,
        )
        trace.event("input", {"turns": len(clean)})
        try:
            result = run_chat(service, client, clean)
        except Exception:
            trace.finish(status="llm_failed")
            conn.commit()
            raise
        trace.event("llm_output", {"tools": result.tools, "tokens": result.tokens})
        trace.add_tokens(result.tokens or 0)
        trace.finish(status="ok")
        conn.commit()
        return {
            "answer": result.answer,
            "warnings": result.warnings,
            "tools": result.tools,
            "suggestions": result.suggestions,
            "estimates": result.estimates,
            "tokens": result.tokens,
            "model": client.model,
            "raw": result.raw,
        }

    def _locate(self, conn, body: dict) -> dict:
        import hashlib

        from strength_coach.intelligence.knowledge import retrieval
        from strength_coach.intelligence.knowledge.allowlist import load_config as load_knowledge
        from strength_coach.intelligence.model import ensure_daily_budget, run_locate
        from strength_coach.trace.run import RunTrace
        from strength_coach.web import search as ui_search

        query = body.get("query")
        if not isinstance(query, str) or not query.strip():
            raise FieldError("query must be text", {"query": "required"})
        query = query.strip()
        if len(query) > 200:
            raise FieldError("query is too long", {"query": "max 200 characters"})

        settings = load_settings()
        if not settings.enabled:
            raise ValueError("LLM is disabled or incomplete; configure it in Settings")
        client = build_client(settings)
        try:
            ensure_daily_budget(conn, settings.daily_tokens)
        except Exception as exc:
            raise ValueError(str(exc)) from exc

        found = ui_search.search(query, limit=8)
        live = body.get("live")
        targets = (
            _merge_live(live, found["results"]) if isinstance(live, list) else found["results"]
        )
        knowledge = load_knowledge()
        chunks = retrieval.search(knowledge.index_path, query, top_k=6, max_chars=12_000)
        trace = RunTrace.start(
            conn,
            input_hash=hashlib.sha256(query.encode("utf-8")).hexdigest(),
            llm_model=client.model,
        )
        trace.event(
            "input",
            {"chars": len(query), "targets": len(targets), "sources": len(chunks)},
        )
        try:
            result = run_locate(
                client,
                query,
                targets,
                [
                    {
                        "path": chunk.path,
                        "heading": chunk.heading,
                        "line_start": chunk.line_start,
                        "line_end": chunk.line_end,
                        "text": chunk.text,
                    }
                    for chunk in chunks
                ],
            )
        except Exception:
            trace.finish(status="llm_failed")
            conn.commit()
            raise
        trace.event("llm_output", {"tokens": result.tokens, "verified": result.verified})
        trace.add_tokens(result.tokens or 0)
        trace.finish(status="ok")
        conn.commit()
        return {
            "query": query,
            "answer": result.answer,
            "verified": result.verified,
            "warning": result.warning,
            "results": targets,
            "sources": list(result.sources),
            "tokens": result.tokens,
            "model": client.model,
        }

    @staticmethod
    def _retrieval_settings(config) -> dict:
        return {
            "top_k": config.top_k,
            "max_context_chars": config.max_context_chars,
            "max_answer_words": config.max_answer_words,
        }

    def _review(self, conn, body: dict) -> dict:
        import hashlib

        from strength_coach.agents.client import LLMError
        from strength_coach.intelligence.auth import INTERNAL_PRINCIPAL
        from strength_coach.intelligence.config import load_config
        from strength_coach.intelligence.model import (
            NarrativeBudgetError,
            ensure_daily_budget,
            narrative_facts,
        )
        from strength_coach.intelligence.model.review import (
            ReviewValidationError,
            run_review,
        )
        from strength_coach.intelligence.service import IntelligenceService
        from strength_coach.trace.run import RunTrace

        session_id = body.get("session_id")
        if not isinstance(session_id, str) or not session_id.strip():
            raise FieldError("session_id is required", {"session_id": "choose a session"})
        session_id = session_id.strip()
        # The facts include notes, form ratings and symptoms, so the disclosure is mandatory
        # here rather than inferred from the envelope's privacy class.
        if not _truth(body.get("health_consent")):
            raise FieldError(
                "health-data consent is required before sending these facts to the model",
                {"health_consent": "explicit consent is required for a session review"},
            )
        settings = load_settings()
        if not settings.enabled:
            raise ValueError("LLM is disabled or incomplete; configure it in Settings")
        client = build_client(settings)
        service = IntelligenceService(conn, config=load_config())
        result = service.execute(
            INTERNAL_PRINCIPAL, "get_session_review_facts", {"session_id": session_id}
        )
        if not result.ok:
            error = result.error
            assert error is not None
            raise ValueError(f"{error.code}: {error.message}")
        envelope = result.envelope
        assert envelope is not None
        try:
            ensure_daily_budget(conn, settings.daily_tokens)
        except NarrativeBudgetError as exc:
            raise ValueError(str(exc)) from exc
        trace = RunTrace.start(
            conn,
            input_hash=hashlib.sha256(session_id.encode("utf-8")).hexdigest(),
            llm_model=client.model,
        )
        trace.event(
            "input", {"capability": envelope.capability, "session_id": session_id}
        )
        try:
            review = run_review(client, envelope, trace)
        except (LLMError, ReviewValidationError):
            trace.finish(status="llm_failed")
            conn.commit()
            raise
        except Exception:
            # A trace must never be left claiming "running" after an unexpected failure.
            trace.finish(status="error")
            conn.commit()
            raise
        # The review is append-only history: the run event is the durable artifact until a
        # dedicated table earns its migration. "artifact" is the existing run_event kind.
        trace.event(
            "artifact", {"type": "session_review", "session_id": session_id, **review}
        )
        trace.finish(status="ok")
        conn.commit()
        return {
            "review": review,
            "warnings": review.get("warnings", []),
            "raw": json.dumps(narrative_facts(envelope), indent=2, ensure_ascii=False),
            "model": client.model,
            "tokens": review.get("tokens"),
            "run_id": trace.run_id,
        }

    def _stored_review(self, conn, session_id: str, run_id: str) -> dict:
        row = conn.execute(
            "SELECT payload FROM run_event WHERE run_id = ? AND kind = 'artifact' "
            "ORDER BY seq DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        if row is None:
            raise FieldError(
                "no stored review for that run", {"review_run_id": "generate a review first"}
            )
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError) as exc:
            raise FieldError(
                "the stored review is not readable", {"review_run_id": "invalid review"}
            ) from exc
        if not isinstance(payload, dict) or payload.get("type") != "session_review":
            raise FieldError(
                "that run is not a session review", {"review_run_id": "not a review"}
            )
        # The review text becomes part of the prompt. Refuse a run that belongs to another
        # session so a caller cannot inject arbitrary text as "the review".
        if payload.get("session_id") != session_id:
            raise FieldError(
                "the stored review does not belong to this session",
                {"review_run_id": "session mismatch"},
            )
        return {
            key: value
            for key, value in payload.items()
            if key not in ("type", "session_id")
        }

    def _review_chat(self, conn, body: dict) -> dict:
        import hashlib

        from strength_coach.agents.client import LLMError
        from strength_coach.intelligence.auth import INTERNAL_PRINCIPAL
        from strength_coach.intelligence.config import load_config
        from strength_coach.intelligence.model import (
            NarrativeBudgetError,
            ensure_daily_budget,
        )
        from strength_coach.intelligence.model.chat import run_review_chat
        from strength_coach.intelligence.model.review import ReviewValidationError
        from strength_coach.intelligence.service import IntelligenceService
        from strength_coach.trace.run import RunTrace

        session_id = body.get("session_id")
        if not isinstance(session_id, str) or not session_id.strip():
            raise FieldError("session_id is required", {"session_id": "choose a session"})
        session_id = session_id.strip()
        run_id = body.get("review_run_id")
        if not isinstance(run_id, str) or not run_id.strip():
            raise FieldError(
                "review_run_id is required", {"review_run_id": "generate a review first"}
            )
        run_id = run_id.strip()
        clean = self._clean_chat_messages(body)
        if not _truth(body.get("health_consent")):
            raise FieldError(
                "health-data consent is required before sending these facts to the model",
                {"health_consent": "explicit consent is required for a session review"},
            )
        settings = load_settings()
        if not settings.enabled:
            raise ValueError("LLM is disabled or incomplete; configure it in Settings")
        client = build_client(settings)
        review = self._stored_review(conn, session_id, run_id)
        service = IntelligenceService(conn, config=load_config())
        result = service.execute(
            INTERNAL_PRINCIPAL, "get_session_review_facts", {"session_id": session_id}
        )
        if not result.ok:
            error = result.error
            assert error is not None
            raise ValueError(f"{error.code}: {error.message}")
        envelope = result.envelope
        assert envelope is not None
        try:
            ensure_daily_budget(conn, settings.daily_tokens)
        except NarrativeBudgetError as exc:
            raise ValueError(str(exc)) from exc
        trace = RunTrace.start(
            conn,
            input_hash=hashlib.sha256(
                json.dumps([session_id, run_id, clean], sort_keys=True).encode("utf-8")
            ).hexdigest(),
            llm_model=client.model,
        )
        trace.event(
            "input",
            {"session_id": session_id, "review_run_id": run_id, "turns": len(clean)},
        )
        try:
            answer = run_review_chat(client, clean, envelope, review)
        except (LLMError, ReviewValidationError):
            trace.finish(status="llm_failed")
            conn.commit()
            raise
        except Exception:
            trace.finish(status="error")
            conn.commit()
            raise
        trace.event("llm_output", {"tools": answer.tools, "tokens": answer.tokens})
        trace.add_tokens(answer.tokens or 0)
        trace.finish(status="ok")
        conn.commit()
        return {
            "answer": answer.answer,
            "warnings": answer.warnings,
            "suggestions": answer.suggestions,
            "estimates": answer.estimates,
            "tools": answer.tools,
            "tokens": answer.tokens,
            "model": client.model,
        }

    def _narrate(self, conn, body: dict) -> dict:
        import hashlib

        from strength_coach.intelligence.auth import INTERNAL_PRINCIPAL
        from strength_coach.intelligence.config import load_config
        from strength_coach.intelligence.errors import IntelligenceError
        from strength_coach.intelligence.model import (
            NarrativeBudgetError,
            NarrativeValidationError,
            ensure_daily_budget,
            narrate_envelope,
            narrative_facts,
        )
        from strength_coach.intelligence.registry import CAPABILITIES
        from strength_coach.intelligence.service import IntelligenceService
        from strength_coach.trace.run import RunTrace

        capability = str(body.get("capability") or "").strip()
        payload = body.get("payload")
        if payload is None:
            payload = {}
        if not capability:
            raise FieldError("capability is required", {"capability": "choose one"})
        if not isinstance(payload, dict):
            raise FieldError("payload must be a JSON object", {"payload": "JSON object"})
        try:
            spec = CAPABILITIES.get(capability)
        except IntelligenceError:
            spec = None  # let execute() report the unknown capability as before
        if spec is not None and not spec.narratable:
            raise FieldError(
                f"{capability} is not available on the narrate path; use the dedicated "
                "session review",
                {"capability": "choose a narratable capability"},
            )
        health_consent = _truth(body.get("health_consent"))
        settings = load_settings()
        if not settings.enabled:
            raise ValueError("LLM is disabled or incomplete; configure it in Settings")
        client = build_client(settings)
        service = IntelligenceService(conn, config=load_config())
        result = service.execute(INTERNAL_PRINCIPAL, capability, payload)
        if not result.ok:
            error = result.error
            assert error is not None
            raise ValueError(f"{error.code}: {error.message}")
        envelope = result.envelope
        assert envelope is not None
        # The privacy boundary is enforced here, not only in the browser: a health-class
        # envelope may not be handed to the remote model without an explicit confirmation.
        # The deterministic facts were already returned to the caller; narration is optional.
        if envelope.privacy.classification == "health" and not health_consent:
            raise FieldError(
                "health-data consent is required before sending these facts to "
                f"{settings.provider} / {client.model}",
                {"health_consent": "explicit consent is required for health capabilities"},
            )
        try:
            ensure_daily_budget(conn, settings.daily_tokens)
        except NarrativeBudgetError as exc:
            raise ValueError(str(exc)) from exc
        trace = RunTrace.start(
            conn,
            input_hash=hashlib.sha256(
                json.dumps([capability, payload], sort_keys=True).encode("utf-8")
            ).hexdigest(),
            llm_model=client.model,
        )
        trace.event("input", {"capability": capability, "payload": payload})
        try:
            narrative = narrate_envelope(client, envelope, trace)
        except (LLMError, NarrativeValidationError):
            trace.finish(status="llm_failed")
            conn.commit()
            raise
        trace.finish(status="ok")
        conn.commit()
        return {
            "headline": narrative.headline,
            "observations": list(narrative.observations),
            "limitations": list(narrative.limitations),
            "warnings": list(narrative.warnings),
            "estimates": list(narrative.estimates),
            "raw": json.dumps(narrative_facts(envelope), indent=2, ensure_ascii=False),
            "tokens": narrative.tokens,
            "model": client.model,
        }

    def _save_llm_settings(self, body: dict) -> dict:
        try:
            return update_llm_settings(
                enabled=_truth(body.get("enabled")),
                model=str(body.get("model") or ""),
                base_url=str(body.get("base_url") or ""),
                api_key=(str(body["api_key"]) if body.get("api_key") else None),
                clear_api_key=_truth(body.get("clear_api_key")),
                temperature=float(body.get("temperature", 0.2)),
                max_tokens=int(body.get("max_tokens", 700)),
                daily_tokens=int(body.get("daily_tokens", 150_000)),
                timeout_s=float(body.get("timeout_s", 30.0)),
            )
        except LLMConfigError as exc:
            text = str(exc)
            field = next(
                (name for name in ("model", "base_url", "temperature", "max_tokens", "daily_tokens", "timeout_s")
                 if name in text),
                "settings",
            )
            raise FieldError(text, {field: text}) from exc
        except (TypeError, ValueError) as exc:
            raise FieldError(str(exc), {"temperature": str(exc)}) from exc

    def _test_llm(self) -> dict:
        settings = load_settings()
        if not settings.enabled:
            raise ValueError("LLM is disabled or incomplete")
        client = build_client(settings)
        try:
            response = client.complete(
                "Reply with the single word: ready.",
                system="You are a connection test. Reply only with the requested word.",
            )
        except LLMError as exc:
            raise ValueError(str(exc)) from exc
        return {
            "ok": True,
            "model": response.model,
            "tokens": response.tokens,
            "text": response.text[:200],
        }

    # --- data -------------------------------------------------------------
    def _overview(self, conn) -> dict:
        today = datetime.date.today().isoformat()
        profile = queries.athlete_profile(conn, as_of=today)
        block_week, core_context = _programme_block_week(conn, today)
        signal = injury_signal.compute(
            conn, today, ramp_week=block_week, core_context=core_context
        ).as_dict()
        # The Today card reads the compact fields; the summary alone no longer carries them.
        cardio = cardio_metrics.activity_summary(conn, weeks=4)
        cardio.update(cardio_metrics.dashboard_card(cardio))
        active = workout.active_workout(conn)
        resolved = settings_profile.feature_settings(conn, today)
        local_deloads, local_deload_evaluation = rust_deload.local_state(
            conn, today, config=resolved.deload,
            injury_config=resolved.injuries,
        )
        return {
            "today": today,
            "profile": dict(profile) if profile else None,
            "block_week": block_week,
            "programme_header": programme_feature.header(
                conn, today, live_plan=(active or {}).get("plan"),
                core_context=core_context,
            ),
            "illness": illness_feature.state(conn, today),
            "cardio": cardio,
            "injury_signal": signal,
            "local_deloads": local_deloads,
            "local_deload_evaluation": local_deload_evaluation,
            "sessions": _session_rows(conn, 12),
        }

    def _web_ios_plans(self, conn) -> dict:
        """Read-only browser view of each active phone pairing's live issued plan.

        This is a display surface over ``ios_issued_plan`` and never starts, edits, consumes,
        supersedes or deletes a plan. The phone remains the only caller that starts it.
        """
        today = plan_validity.london_today().isoformat()
        now_iso = ios_workflow.now_iso()
        plans: list[dict[str, Any]] = []
        for pairing in ios_workflow.active_phone_pairings(conn):
            row = ios_workflow.current_plan(conn, pairing)
            if row is None:
                continue
            status = str(row["status"])
            if status in {"queued", "building"}:
                if str(row["request_expires_at"]) <= now_iso:
                    continue
            elif status == "ready":
                if row["plan_expires_at"] is not None and str(row["plan_expires_at"]) <= now_iso:
                    continue
            elif status != "error":
                continue
            plan = (
                json.loads(row["plan_json"])
                if status == "ready" and row["plan_json"] else None
            )
            device = conn.execute(
                "SELECT label, last_seen_at, created_at FROM ios_device WHERE device_id = ?",
                (pairing,),
            ).fetchone()
            error = None
            if status == "error":
                error = {
                    "code": row["error_code"] or "build_failed",
                    "message": row["error_message"] or "the plan could not be built",
                }
            valid = plan_validity.row_is_valid(conn, row)
            if status in {"queued", "building"} and not row["validity_fingerprint"]:
                # The worker treats a legacy queued/building row as buildable from current
                # inputs; only a ready legacy plan is unprovable.
                valid = True
            plans.append({
                "pairing_device_id": pairing,
                "pairing_label": str(device["label"]) if device is not None else pairing,
                "pairing_created_at": (
                    device["created_at"] if device is not None else None
                ),
                "last_seen_at": (
                    device["last_seen_at"] if device is not None else None
                ),
                "issued_plan_id": row["issued_plan_id"],
                "execution_id": row["execution_id"],
                "status": status,
                "plan_origin": row["plan_origin"],
                "for_date": row["for_date"],
                "created_at": row["created_at"],
                "ready_at": row["ready_at"],
                "request_expires_at": row["request_expires_at"],
                "plan_expires_at": row["plan_expires_at"],
                "session_type": row["session_type"] or row["requested_session_type"],
                "session_label": (plan or {}).get("session_label"),
                "validity": (
                    "current" if valid else "stale"
                ),
                "stats": self._web_ios_plan_stats(plan),
                "items": self._web_ios_plan_items(plan),
                "warnings": list((plan or {}).get("warnings") or []),
                "error": error,
                "amendment": (
                    (plan or {}).get("notes", {}).get("amendment")
                    if isinstance((plan or {}).get("notes"), dict) else None
                ),
            })
        # The phone actually in use is the one most recently seen; older pairings that have
        # not been revoked remain visible below it so their live plans are not hidden.
        plans.sort(
            key=lambda item: (
                str(item.get("last_seen_at") or ""),
                str(item.get("created_at") or ""),
            ),
            reverse=True,
        )
        return {"today": today, "plans": plans}

    @staticmethod
    def _clear_paired_device(conn, body: dict) -> dict:
        """Revoke one browser-selected pairing and return the refreshed device list."""
        device_id = body.get("device_id")
        if not isinstance(device_id, str) or not device_id.strip():
            raise FieldError("device_id is required", {"device_id": "required"})
        result = ios_devices.revoke_device(conn, device_id.strip())
        if result is None:
            raise RequestError(404, "device not found")
        return {"result": result, "devices": ios_devices.list_devices(conn)}

    @staticmethod
    def _web_ios_plan_items(plan: dict[str, Any] | None) -> list[dict[str, Any]]:
        """Display-only item summaries from an issued plan; never a prescription read."""
        if not isinstance(plan, dict):
            return []
        # The full item is already the phone's plan entry (including set_groups and warmup);
        # copying it lets the read-only exercise disclosure show the same details.
        return [dict(item) for item in plan.get("items") or [] if isinstance(item, dict)]

    @staticmethod
    def _web_ios_plan_stats(plan: dict[str, Any] | None) -> dict[str, Any]:
        """Read-only planned-item counts for the browser's phone-plan panel."""
        if not isinstance(plan, dict):
            return {}
        raw_items = plan.get("items") or []
        items = [item for item in raw_items if isinstance(item, dict)]
        notes_raw = plan.get("notes")
        notes: dict[str, Any] = notes_raw if isinstance(notes_raw, dict) else {}
        session_time_raw = notes.get("session_time")
        session_time: dict[str, Any] = (
            session_time_raw if isinstance(session_time_raw, dict) else {}
        )
        return {
            "item_count": len(items),
            "planned_sets": sum(
                int(item.get("sets") or 0) for item in items
                if isinstance(item.get("sets"), (int, float))
                and not isinstance(item.get("sets"), bool)
            ),
            "unknown_loads": sum(1 for item in items if item.get("load_kg") is None),
            "estimated_minutes": session_time.get("estimated_minutes"),
            "planned_minutes": session_time.get("planned_minutes"),
        }

    def _import(self, conn, body: dict) -> dict:
        """Import one uploaded training CSV body without writing it to disk.

        The browser sends text, not paths: there is no filesystem surface to traverse. The
        raw rows (with their hash) are the durable record inside SQLite. The readiness CSV is
        no longer accepted.
        """
        def content(part_name: str) -> tuple[str, str]:
            part = body.get(part_name) or {}
            if not isinstance(part, dict):
                raise ValueError(f"{part_name} must be an object with name and text")
            name = str(part.get("name") or part_name + ".csv")
            text = part.get("text")
            if not isinstance(text, str) or not text.strip():
                raise ValueError(f"{part_name} file is missing or empty")
            if len(text.encode("utf-8")) > MAX_IMPORT_FILE_BYTES:
                raise ValueError(f"{part_name} file is larger than the import limit")
            return name, text

        training_name, training_text = content("training")
        training = io_utils.read_raw_csv_text(training_text)
        report = importer.import_export(
            conn, training,
            training_sha256=hashlib.sha256(training_text.encode("utf-8")).hexdigest(),
        )
        return {
            "training_name": training_name,
            "raw_rows_inserted": report.raw_rows_inserted,
            "raw_rows_overlap": report.raw_rows_overlap,
            "clean_sets_inserted": report.clean_sets_inserted,
            "clean_sets_existing": report.clean_sets_existing,
            "sessions_written": report.sessions_written,
            "quarantined": report.quarantined,
            "issues": report.issues,
            "window_start": report.window_start,
            "window_end": report.window_end,
        }

    def _workout_or_404(self, conn, workout_id: str) -> dict:
        result = workout.get(conn, workout_id)
        if result is None:
            raise ValueError("workout not found")
        return result

    def _performance_e1rm(self, conn, query: dict) -> dict:
        return exercise_reference.performance_e1rm(conn, query)

    def _symptom_history(self, conn, *, limit: int, all_rows: bool) -> dict:
        entries = queries.symptom_entries(conn)
        ordered = list(reversed(entries))
        shown = ordered if all_rows else ordered[:limit]
        return {
            "entries": shown,
            "total": len(ordered),
            "shown": len(shown),
            "has_more": len(shown) < len(ordered),
            "limit": limit,
        }

    def _performance_dose(self, conn, query: dict) -> dict:
        to_date = query.get("to", [datetime.date.today().isoformat()])[0]
        from_date = query.get("from", [to_date])[0]
        group_by = query.get("group_by", ["session"])[0]
        if group_by != "session":
            raise ValueError("group_by must be session")
        sets = queries.clean_sets(conn, start=from_date, end=to_date)
        sessions = queries.sessions(conn, start=from_date, end=to_date)
        exposure_config = exposure_ratio_feature.ExposureConfig.load()
        buckets = []
        for _, row in sessions.iterrows():
            session_id = str(row["session_id"])
            group = sets[sets["session_id"].astype(str).eq(session_id)] if not sets.empty else sets
            work = group[group["is_working_set"].fillna(False).astype(bool)] if not group.empty else group
            tonnage = pd.to_numeric(work["tonnage_kg"], errors="coerce").dropna().sum() if not work.empty else 0.0
            buckets.append({
                "session_id": session_id,
                "date": str(row["occurred_on"])[:10],
                "session_type": row.get("session_type"),
                "working_sets": int(len(work)),
                "hard_sets": monitoring.hard_sets(work, exposure_config),
                "tonnage_kg": round(float(tonnage), 1),
            })
        return {"from": from_date, "to": to_date, "group_by": "session", "buckets": buckets}

    def _relationship_options(self) -> dict:
        entities = exercises.taxonomy().entities
        choices = [
            {"id": str(key), "label": str(value.get("display") or key)}
            for key, value in entities.items()
            if derived_feature.e1rm_applicable(dict(value))
        ]
        return {
            "relationship_types": list(relative_strength_feature.relationship_types()),
            "exercises": sorted(choices, key=lambda item: item["label"].lower()),
            "criteria": [
                "numerator and denominator are distinct known exercises",
                "both sides support a formula e1RM",
                "the pair is not already configured",
                "max_gap_days is positive",
                "max_age_days is at least max_gap_days",
                "min_observations is at least 2",
                "notes are present; ratios are descriptive only",
            ],
        }

    def _relationship_from_body(
        self, body: dict, relationship_id: str | None = None,
    ) -> relative_strength_feature.Relationship:
        numerator = str(body.get("numerator") or "").strip()
        denominator = str(body.get("denominator") or "").strip()
        entities = exercises.taxonomy().entities
        if numerator not in entities or denominator not in entities:
            raise ValueError("choose two known exercises")
        relationship_type = str(body.get("relationship_type") or "").strip()
        try:
            max_gap_days = int(body.get("max_gap_days", 14))
            max_age_days = int(body.get("max_age_days", 42))
            min_observations = int(body.get("min_observations", 2))
        except (TypeError, ValueError) as exc:
            raise ValueError("gap, age and observation fields must be integers") from exc
        label = str(body.get("label") or "").strip() or (
            f"{entities[numerator].get('display') or numerator} / "
            f"{entities[denominator].get('display') or denominator}"
        )
        notes = str(body.get("notes") or "").strip() or (
            "Descriptive relative performance only; not a weakness diagnosis."
        )
        return relative_strength_feature.Relationship(
            id=relationship_id or f"{numerator}_to_{denominator}",
            label=label,
            numerator=numerator,
            denominator=denominator,
            relationship_type=relationship_type,
            max_gap_days=max_gap_days,
            max_age_days=max_age_days,
            min_observations=min_observations,
            notes=notes,
        )

    @staticmethod
    def _check_relationship_revision(body: dict, *, required: bool) -> None:
        supplied = str(body.get("revision") or "").strip()
        if required and not supplied:
            raise ValueError("revision is required; reload the pair list and retry")
        if supplied and supplied != relative_strength_feature.relationship_config_revision():
            raise RequestError(409, "relationship configuration changed; reload and retry")

    @staticmethod
    def _relationship_payload(
        relationships: list[relative_strength_feature.Relationship],
    ) -> dict:
        records = relative_strength_feature.load_relationships_with_sources()
        canonical_ids = relative_strength_feature.canonical_relationship_ids()
        sources = {
            item.id: {"source": source, "source_kind": kind}
            for item, source, kind in records
        }
        hidden = relative_strength_feature.hidden_relationships()
        return {
            "ok": True,
            "revision": relative_strength_feature.relationship_config_revision(),
            "relationships": [
                {
                    "id": item.id,
                    "label": item.label,
                    "numerator": item.numerator,
                    "denominator": item.denominator,
                    "relationship_type": item.relationship_type,
                    "max_gap_days": item.max_gap_days,
                    "max_age_days": item.max_age_days,
                    "min_observations": item.min_observations,
                    "notes": item.notes,
                    "source": sources.get(item.id, {}).get("source", "canonical config"),
                    "source_kind": sources.get(item.id, {}).get("source_kind", "canonical_config"),
                    "origin": "canonical" if item.id in canonical_ids else "local",
                }
                for item in relationships
            ],
            "hidden": [
                {"id": item.id, "label": item.label, "origin": "canonical",
                 "source": "locally hidden canonical pair", "source_kind": "local_override"}
                for item in hidden
            ],
        }

    def _relationship_list(self) -> dict:
        return self._relationship_payload(relative_strength_feature.load_relationships())

    def _add_relationship(self, body: dict) -> dict:
        self._check_relationship_revision(body, required=True)
        relationship = self._relationship_from_body(body)
        relationships = relative_strength_feature.append_relationship(relationship)
        _READ_CACHE.clear()
        return self._relationship_payload(relationships)

    def _relationship_action(self, relationship_id: str, action: str, body: dict) -> dict:
        self._check_relationship_revision(body, required=True)
        if action == "update":
            relationship = self._relationship_from_body(body, relationship_id)
            relationships = relative_strength_feature.update_relationship(relationship)
        elif action == "delete":
            relationships = relative_strength_feature.delete_relationship(relationship_id)
        elif action == "reset":
            relationships = relative_strength_feature.reset_relationship(relationship_id)
        else:
            raise ValueError("unknown relationship action")
        _READ_CACHE.clear()
        return self._relationship_payload(relationships)

    def _performance_ratios(self, conn, query: dict) -> dict:
        to_date = query.get("to", [datetime.date.today().isoformat()])[0]
        from_date = query.get("from", [to_date])[0]
        relationship_id = query.get("relationship_id", [None])[0]
        relationships = relative_strength_feature.load_relationships()
        selected = [item for item in relationships if relationship_id in (None, item.id)]
        exercise_ids = sorted({
            exercise for item in selected for exercise in (item.numerator, item.denominator)
        })
        lookback_starts = [
            (
                datetime.date.fromisoformat(from_date)
                - datetime.timedelta(days=max(item.max_age_days, item.max_gap_days))
            ).isoformat()
            for item in selected
        ] + [
            (
                datetime.date.fromisoformat(to_date)
                - datetime.timedelta(days=item.max_age_days)
            ).isoformat()
            for item in selected
        ]
        history_start = min(lookback_starts) if lookback_starts else to_date
        sets = queries.clean_sets(conn, start=history_start, end=to_date)
        points_by_exercise = {
            exercise: strength_trend_feature.observations(
                conn, exercise, "1900-01-01", to_date, frame=sets
            )
            for exercise in exercise_ids
        }
        values = []
        for relationship in selected:
            current = relative_strength_feature.current_ratio(
                conn, relationship, to_date, points=points_by_exercise
            )
            values.append({
                "current": (
                    cast(Any, current).as_dict()
                    if hasattr(current, "as_dict") else current
                ),
                "trend": relative_strength_feature.ratio_trend(
                    conn, relationship, from_date, to_date,
                    points=points_by_exercise,
                ),
            })
        return {
            "from": from_date,
            "to": to_date,
            "basis": "raw_formula_epley_rir",
            "relationships": values,
        }

    def _summary_or_error(self, conn, workout_id: str) -> dict:
        result = workout.get(conn, workout_id)
        if result is None:
            raise UnknownSessionError("workout not found")
        if result.get("status") != "completed":
            raise workout.WorkoutNotCompleted("workout is not completed")
        return workout.summary(conn, workout_id)

    def _workout_stats_or_error(self, conn, workout_id: str) -> dict:
        """Display-only draft workout stats for the browser, 404 when unknown."""
        if workout.get(conn, workout_id) is None:
            raise UnknownSessionError("workout not found")
        return workout.live_stats(conn, workout_id)

    def _workout_start(self, conn, body: dict) -> dict:
        issued_plan_id = body.get("issued_plan_id")
        if issued_plan_id is not None:
            if not isinstance(issued_plan_id, str) or not issued_plan_id.strip():
                raise FieldError(
                    "issued_plan_id must be a non-empty string",
                    {"issued_plan_id": "invalid"},
                )
            return self._workout_start_shared_plan(
                conn, issued_plan_id.strip(), body,
            )
        if not _truth(body.get("start_anyway")):
            # A plan issued to the phone for today is a session the athlete may already have
            # performed offline. Warn instead of blocking, and let the web start proceed only
            # on an explicit confirmation (D1).
            pending = conn.execute(
                "SELECT issued_plan_id FROM ios_issued_plan "
                "WHERE consumed_at IS NULL AND superseded_at IS NULL "
                "  AND status IN ('queued', 'building', 'ready') "
                "  AND for_date = ? "
                "  AND (plan_expires_at IS NULL OR plan_expires_at > ?) "
                "ORDER BY created_at DESC LIMIT 1",
                (
                    datetime.date.today().isoformat(),
                    ios_workflow.now_iso(),
                ),
            ).fetchone()
            if pending is not None:
                raise RequestError(
                    409,
                    "a workout plan was issued to your phone today; "
                    "confirm to start a separate session on the web",
                    code="plan_pending_for_phone",
                )
        for_date = str(body.get("date") or datetime.date.today().isoformat())
        plan = cast(Mapping[str, Any], body.get("plan"))
        # Readiness is no longer captured or stored from a start; an old client may still
        # send the field and it is ignored.
        # Persist the committed plan and start the workout in one transaction. A failed start
        # (including an already-active workout) leaves no orphan prescription.
        conn.execute("BEGIN IMMEDIATE")
        try:
            supplied_prescription = body.get("prescription_id")
            if supplied_prescription:
                exists = conn.execute(
                    "SELECT 1 FROM prescription WHERE prescription_id = ?",
                    (str(supplied_prescription),),
                ).fetchone()
                if exists is None:
                    raise ValueError("prescription_id does not exist")
                prescription_id = str(supplied_prescription)
            else:
                prescription_id = prescription_persistence.store_plan(conn, plan)
            result = workout.start(
                conn,
                for_date=for_date,
                plan=plan,
                session_type=(plan or {}).get("session_type") if isinstance(plan, dict) else None,
                prescription_id=prescription_id,
                note=body.get("note") or None,
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return {"workout": result}

    def _workout_start_shared_plan(
        self, conn, issued_plan_id: str, body: dict,
    ) -> dict:
        """Atomically claim a live issued plan from the web and start its workout."""
        now_iso = ios_workflow.now_iso()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row_raw = conn.execute(
                "SELECT * FROM ios_issued_plan WHERE issued_plan_id = ?",
                (issued_plan_id,),
            ).fetchone()
            if row_raw is None:
                raise RequestError(404, "issued plan not found", code="plan_not_found")
            row = dict(row_raw)
            if row["consumed_at"] is not None:
                # The phone may already have started this plan (offline start
                # synced first): that workout is this plan's execution, so
                # return it instead of creating a duplicate or refusing.
                existing = (
                    workout.get(conn, row["workout_id"])
                    if row["workout_id"] else None
                )
                if (
                    existing is not None
                    and row["execution_id"]
                    and existing["workout_id"] == str(row["execution_id"])
                    and existing["status"] == "in_progress"
                ):
                    conn.execute("COMMIT")
                    return {"workout": existing}
                raise RequestError(
                    410, "issued plan has already been used", code="plan_consumed",
                )
            if row["superseded_at"] is not None:
                raise RequestError(
                    410, "a newer issued plan replaced this one", code="plan_superseded",
                )
            if row["status"] != "ready" or not row["plan_json"]:
                raise RequestError(
                    409, "issued plan is not ready", code="plan_not_ready",
                )
            if row["plan_expires_at"] is None or str(row["plan_expires_at"]) <= now_iso:
                raise RequestError(410, "issued plan has expired", code="plan_expired")
            if not plan_validity.row_is_valid(conn, row):
                raise RequestError(
                    410,
                    "settings changed since this plan was issued; request a new plan",
                    code="plan_superseded",
                )
            try:
                plan = json.loads(str(row["plan_json"]))
            except (TypeError, ValueError) as exc:
                raise RequestError(
                    400, "issued plan is invalid", code="validation_failed",
                ) from exc
            if not isinstance(plan, dict):
                raise RequestError(
                    400, "issued plan is invalid", code="validation_failed",
                )
            written = None
            prescription_id = row["prescription_id"]
            if not prescription_id:
                written = prescription_persistence.store_plan(conn, plan)
                prescription_id = written
            result = workout.start(
                conn,
                for_date=str(row["for_date"]),
                plan=plan,
                session_type=row["session_type"],
                prescription_id=prescription_id,
                note=body.get("note") or None,
                # The plan names the execution, exactly as on the iOS start
                # path: a phone offline start of this plan and this web start
                # are the same workout, so the phone's later replay reconciles
                # by identity instead of arriving as a consumed-plan conflict.
                # Legacy rows without an execution id keep the old random id.
                workout_id=str(row["execution_id"]) if row["execution_id"] else None,
            )
            consumed = ios_workflow.consume_plan(
                conn, issued_plan_id, result["workout_id"], now_iso,
                prescription_id=written,
            )
            if consumed != 1:
                raise RequestError(
                    410, "issued plan has already been used", code="plan_consumed",
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return {"workout": result}

    def _workout_action(self, conn, path: str, body: dict) -> dict:
        parts = [part for part in path.split("/") if part]
        if len(parts) < 4:
            raise ValueError("workout action is required")
        workout_id = parts[2]
        action = parts[3]
        if action == "import":
            if len(parts) > 4 and parts[4] == "undo":
                return {"workout": workout.undo_import(conn, workout_id)}
            imported = workout.import_csv(
                conn, workout_id, str(body.get("text") or ""),
                apply=_truth(body.get("apply")),
                rep_text=str(body.get("rep_text") or "") or None,
            )
            return {"workout": imported["workout"], "preview": imported["preview"]}
        if action == "form":
            return {"workout": workout.set_form_rating(
                conn, workout_id,
                exercise_id=str(body.get("exercise_id") or ""),
                rating=int(cast(Any, body.get("rating"))),
                note=body.get("note") or None,
            )}
        if action == "sets":
            source = str(body.get("source") or "manual")
            if source == "manual":
                reps, rir, load, velocity = _manual_set_values(body)
            else:
                reps = _integer(body.get("reps"))
                rir = _integer(body.get("rir"))
                load = _number(body.get("load_kg"))
                velocity = _number(body.get("velocity"))
            result = workout.add_set(
                conn, workout_id,
                exercise_id=str(body.get("exercise_id") or ""),
                load_kg=load,
                reps=reps,
                rir=rir,
                velocity=velocity,
                source=source,
                set_index=_integer(body.get("set_index")),
                plan_item_index=_integer(body.get("plan_item_index")),
                substitutes_plan_item_index=_integer(
                    body.get("substitutes_plan_item_index")
                ),
                rep_velocities=body.get("rep_velocities"),
            )
        elif action == "update-set":
            # A correction after completion is a late event like any other. Partial:
            # only fields present in the body change; reps is not required.
            result = workout.update_set(
                conn, workout_id, cast(int, _integer(body.get("set_id"))),
                late=True,
                **_correction_values(body, velocity_key="velocity"),
            )
        elif action == "remove-set":
            result = workout.remove_set(
                conn, workout_id, cast(int, _integer(body.get("set_id")))
            )
        elif action == "end":
            result = workout.end(
                conn, workout_id,
                session_rpe=_number(body.get("session_rpe")),
                not_recorded=_truth(body.get("not_recorded")),
                duration_min=_number(body.get("duration_min")),
                productivity=_integer(body.get("productivity")),
                notes=body.get("notes") or None,
            )
        elif action == "abandon":
            result = workout.abandon(conn, workout_id)
        else:
            raise ValueError("unknown workout action")
        return {"workout": result}

    def _save_review_task(self, conn, body: dict) -> dict:
        task_key = str(body.get("task_key") or "").strip()
        if task_key not in {
            "fatigue_signals",
        }:
            raise ValueError("unknown periodic review task")
        action = str(body.get("action") or "completed").strip().lower()
        on_date = str(body.get("date") or datetime.date.today().isoformat())
        decision = body.get("decision") if action == "completed" else None
        note = body.get("note")
        snoozed_until = None
        if action == "snoozed":
            days = int(body.get("snooze_days") or reviews_feature.snooze_days(task_key))
            snoozed_until = (
                datetime.date.fromisoformat(on_date) + datetime.timedelta(days=days)
            ).isoformat()
        repositories.append_maintenance_review(
            conn, task_key=task_key, action=action, reviewed_on=on_date,
            decision=decision, note=note, snoozed_until=snoozed_until,
        )
        return reviews_feature.status(conn, on_date)

    @staticmethod
    def _resolver_preview(conn, body: dict) -> dict:
        """Build a read-only resolver preview with choices and structured failures."""
        for_date = _parse_date(str(body.get("date") or datetime.date.today().isoformat()))
        requested_type = body.get("session_type")
        try:
            session_type = (
                session_choice.choose(conn, for_date, accessory_fallback=False).session_type
                if requested_type in (None, "", "auto") else str(requested_type)
            )
        except resolver.ResolverBuildError as exc:
            return {"ok": False, "code": exc.code, "stage": exc.stage, "message": str(exc),
                    "details": exc.details}
        if _truth(body.get("apply_selection")) or (
            _truth(body.get("selection_confirmed"))
        ):
            raise FieldError(
                "resolver preview does not accept selection overrides",
                {"apply_selection": "resolver owns exercise selection"},
            )
        minimum_session = _truth(body.get("minimum_session"))
        minimum_include_main = _truth(body.get("minimum_include_main")) and minimum_session
        technique_throttle = _truth(body.get("technique_throttle"))
        raw_patterns = body.get("technique_throttle_pattern")
        if isinstance(raw_patterns, list):
            patterns = list(dict.fromkeys(str(value).strip() for value in raw_patterns))
            technique_patterns = None if patterns in ([], [""]) else patterns
        elif isinstance(raw_patterns, str):
            technique_patterns = raw_patterns.strip() or None
        else:
            technique_patterns = None
        target_minutes = _web_minimum_target(
            body.get("target_minutes"), minimum_session=minimum_session,
        )
        top_set_raw = body.get("top_set_intent")
        if top_set_raw in (None, ""):
            top_set_intent = None
        elif isinstance(top_set_raw, str) and top_set_raw in (
            "off", "preferred", "required"
        ):
            top_set_intent = top_set_raw
        else:
            raise FieldError(
                "top_set_intent must be off, preferred or required",
                {"top_set_intent": "must be off, preferred or required"},
            )
        resolved_settings = settings_profile.feature_settings(conn, for_date)
        preview_injury_config = resolved_settings.injuries
        preview_context = deload_feature.DeloadContext(presentation="preview")
        rust_enabled = bool(
            (settings_profile.state(conn, for_date).get("resolved") or {}).get(
                "rust_resolver.enabled"
            )
        )
        options = EvaluationInputs(
            minimum_session=minimum_session,
            minimum_target_minutes=target_minutes,
            minimum_include_main=minimum_include_main,
            technique_throttle=technique_throttle,
            technique_throttle_pattern=technique_patterns,
            # Flag-on the build derives the deload in the core (issue #125);
            # the Python composition is the flag-off path's only.
            deload_derived=None if rust_enabled else deload_feature.compose_build_decision(
                conn, for_date, preview_context,
                config=resolved_settings.deload,
                injury_config=preview_injury_config,
            ),
            drop_confirmed=_truth(body.get("drop_confirmed")),
            top_set_intent=top_set_intent,
        )
        build_started = time.perf_counter()
        try:
            if rust_enabled:
                # Preview must show what generation will do: with the
                # Rust flag on that is the Rust build (issue #80).
                from strength_coach.prescribe import rust_prescriber

                prescription = build_prescription(
                    conn,
                    for_date=for_date,
                    session_type=session_type,
                    minimum_session=minimum_session,
                    minimum_target_minutes=target_minutes,
                    minimum_include_main=minimum_include_main,
                    technique_throttle=technique_throttle,
                    technique_throttle_pattern=technique_patterns,
                    # The preview presentation derives applied/suggested
                    # in the build, so the Rust preview records the same
                    # note/warning generation will (issue #125).
                    deload_context=preview_context,
                    drop_confirmed=_truth(body.get("drop_confirmed")),
                    top_set_intent=top_set_intent,
                )
                parts = rust_prescriber.preview_parts(prescription)
                payload = prescription_dict(prescription)
                payload["ok"] = True
                payload["build_ms"] = _elapsed_ms(build_started)
                payload["choices"] = parts["choices"]
                payload["pending_ratings"] = list(
                    (prescription.notes.get("resolver") or {}).get(
                        "pending_ratings"
                    )
                    or []
                )
                payload["beam"] = parts["beam"]
                payload["projected_week"] = prescription.notes.get("volume_budget")
                payload["session_time"] = prescription.notes.get("session_time")
                payload["policy_digest"] = parts["policy_digest"]
                payload["catalogue_digest"] = parts["catalogue_digest"]
                payload["template_digest"] = parts["template_digest"]
                payload["input_hash"] = parts["input_hash"]
                payload["seed"] = parts.get("seed")
                payload["seed_source"] = parts.get("seed_source")
                # The build's own suggestion copy: the core derived the event
                # under the preview presentation, so nothing is re-derived here.
                payload["scheduled_suggestion"] = (
                    prescription.notes.get("deload_suggestion") or {}
                ).get("reason")
                return payload
            from strength_coach.prescribe import rust_prescriber

            resolved = resolver.build_resolved(
                conn,
                for_date=for_date,
                session_type=session_type,
                inputs=options,
                # Preview of a stored plan stays on its draw; a fresh
                # preview draws entropy and reports the seed.
                seed=rust_prescriber.stored_seed_for(
                    conn, for_date=for_date, session_type=session_type
                ),
            )
        except resolver.ResolverBuildError as exc:
            return {
                "ok": False,
                "code": exc.code,
                "stage": exc.stage,
                "message": str(exc),
                "build_ms": _elapsed_ms(build_started),
                "beam": (
                    exc.beam_result.as_dict()
                    if exc.beam_result is not None else None
                ),
                "details": exc.details,
            }
        prescription = resolved.prescription
        derived_applied, derived_suggestion, _derived_diag = (
            options.deload_derived or (None, None, {})
        )
        suggestion_reason = (
            deload_feature.suggestion_copy(
                derived_suggestion,
                derived_applied
                if derived_applied is not None
                and derived_applied.trigger in ("reactive", "reactive_local")
                else None,
                config=resolved_settings.deload,
            )
            if derived_suggestion is not None else None
        )
        if derived_suggestion is not None and suggestion_reason is not None:
            prescription = deload_mod.suggest(
                prescription, derived_suggestion, reason=suggestion_reason
            )
        assignment = dict(resolved.assignment)
        choices = []
        for slot in resolved.pools.template.slots:
            selected = assignment.get(slot.id)
            if selected is None:
                continue
            ranked = list(resolved.pools.pools.get(slot.id, ()))
            suggestions = list(resolved.pools.suggestions.get(slot.id, ()))
            choices.append({
                "slot_id": slot.id,
                "chosen": selected,
                "pattern": (
                    resolved.pools.candidate_patterns.get(slot.id, {}).get(selected)
                ),
                "rank": ranked.index(selected) + 1 if selected in ranked else None,
                "pool_size": len(ranked),
                "alternatives": [item for item in ranked if item != selected],
                "suggestions": suggestions,
                "reasons": [
                    "selected by the joint evaluator from the eligible candidate pool"
                ],
            })
        payload = prescription_dict(prescription)
        payload["ok"] = True
        # Wall-clock for the build itself. Display-only: it is returned to the panel and
        # stripped before the preview is frozen into a workout.
        payload["build_ms"] = _elapsed_ms(build_started)
        payload["choices"] = choices
        payload["pending_ratings"] = list(
            (prescription.notes.get("resolver") or {}).get("pending_ratings") or []
        )
        payload["beam"] = resolved.beam.as_dict()
        payload["projected_week"] = prescription.notes.get("volume_budget")
        payload["session_time"] = prescription.notes.get("session_time")
        payload["policy_digest"] = resolved.policy_digest
        payload["catalogue_digest"] = resolved.catalogue_digest
        payload["template_digest"] = resolved.template_digest
        payload["input_hash"] = resolved.input_hash
        payload["seed"] = resolved.seed
        payload["seed_source"] = resolved.seed_source
        payload["scheduled_suggestion"] = suggestion_reason
        return payload

    def _postpone_deload(self, conn, body: dict) -> dict:
        """Move the scheduled deload week to a chosen date — the fourth standing choice.

        Unlike defer, this re-anchors the cycle: this block's deload and every later one
        follow the new date (DEC-PROGRAMME-19).
        """
        day = str(body.get("date") or datetime.date.today().isoformat())
        event_id = str(body.get("event_id") or "").strip()
        postponed_until = str(body.get("postponed_until") or "").strip()
        if not postponed_until:
            raise deload_feature.ScheduledDeloadDecisionError(
                "postponed_until is required",
                code="validation_failed", status=400,
            )
        resolved = settings_profile.feature_settings(conn, day)
        scheduled = rust_deload.scheduled_event(
            conn, day, config=resolved.deload
        )
        if scheduled is None or scheduled.event_id != event_id:
            raise deload_feature.ScheduledDeloadDecisionError(
                "there is no scheduled deload event to postpone",
                code="deload_event_changed", status=409,
            )
        operation_id = str(body.get("operation_id") or "").strip() or uuid.uuid4().hex
        return deload_feature.postpone_scheduled_deload(
            conn,
            event=scheduled,
            postponed_until=postponed_until,
            recorded_on=day,
            operation_id=operation_id,
            config=resolved.deload,
        )

    def _ios_postpone_deload(self, conn, device: dict, body: dict) -> dict:
        """iOS route for moving the scheduled deload week."""
        self._ios_closed_fields(body, {"event_id", "postponed_until"})
        try:
            return self._postpone_deload(conn, body)
        except deload_feature.ScheduledDeloadDecisionError as exc:
            raise ios_workflow.IOSWorkflowError(
                exc.status, exc.code, str(exc)
            ) from exc

    def _record_deload_decision(self, conn, body: dict) -> dict:
        """Record a scheduled-deload decision without issuing a prescription.

        The standing card must be able to accept, defer or dismiss before a workout is
        requested. A deferral taken here is spent by the next issuance
        (DEC-PROGRAMME-19).
        """
        day = str(body.get("date") or datetime.date.today().isoformat())
        event_id = str(body.get("event_id") or "").strip()
        decision = str(body.get("decision") or "")
        expected = body.get("expected_decision_id")
        if isinstance(expected, bool) or (
            expected is not None and not isinstance(expected, int)
        ):
            raise deload_feature.ScheduledDeloadDecisionError(
                "expected_decision_id must be an integer or null",
                code="validation_failed", status=400,
            )
        resolved = settings_profile.feature_settings(conn, day)
        scheduled = rust_deload.scheduled_event(
            conn, day, config=resolved.deload
        )
        if scheduled is None or scheduled.event_id != event_id:
            raise deload_feature.ScheduledDeloadDecisionError(
                "there is no scheduled deload event to decide",
                code="deload_event_changed", status=409,
            )
        operation_id = (
            str(body.get("operation_id") or "").strip() or uuid.uuid4().hex
        )
        decision_id = deload_feature.record_scheduled_decision(
            conn,
            event=scheduled,
            decision=decision,
            expected_decision_id=expected,
            operation_id=operation_id,
            issuance_id=None,
            decided_at=datetime.datetime.now(datetime.UTC).isoformat(),
        )
        return {
            "ok": True,
            "decision_id": decision_id,
            "event_id": scheduled.event_id,
            "decision": deload_feature.owner_decision_label(
                {"accept": "accepted", "defer": "deferred",
                 "dismiss": "dismissed"}.get(decision)
            ),
        }

    def _ios_deload_decision(self, conn, device: dict, body: dict) -> dict:
        """iOS route for a decision taken outside an issuance."""
        self._ios_closed_fields(body, {"event_id", "decision", "expected_decision_id"})
        try:
            return self._record_deload_decision(conn, body)
        except deload_feature.ScheduledDeloadDecisionError as exc:
            raise ios_workflow.IOSWorkflowError(
                exc.status, exc.code, str(exc)
            ) from exc

    @staticmethod
    def _prescribe(conn, body: dict) -> dict:
        """Build one prescription from the web form and persist the issued plan.

        The handler validates the request shape first, then resolves the session type and
        deload decision before calling the single deterministic builder. Validation is
        deliberately separate from the build so an invalid form never starts a session.
        """
        for_date = _parse_date(str(body.get("date") or datetime.date.today().isoformat()))
        requested_type = body.get("session_type")
        if _truth(body.get("minimum_accessories_only")) and requested_type in (
            None, "", "auto",
        ):
            raise FieldError(
                "accessories-only minimum session requires an explicit session type",
                {"session_type": "choose a session type for accessory-only minimum"},
            )
        # With no eligible main lift the choice is the safe accessory slots rather than a
        # dead end (DEC-RESOLVER-41).
        choice = (
            session_choice.choose(conn, for_date)
            if requested_type in (None, "", "auto")
            else session_choice.SessionChoice(str(requested_type))
        )
        session_type = choice.session_type
        accessory_fallback = choice.accessory_fallback
        illness_state = illness_feature.state(conn, for_date)
        illness_recovery = _truth(body.get("illness_recovery"))
        illness_ack = _truth(body.get("illness_ack"))
        if illness_state["active"] and not (illness_recovery or illness_ack):
            raise RequestError(
                409,
                "an illness episode is active; choose a recovery session "
                "(illness_recovery) or confirm training (illness_ack)",
                code="illness_decision_required",
            )
        # --- optional session-shaping requests ---
        apply_selection = _truth(body.get("apply_selection"))
        selection_confirmed = _truth(body.get("selection_confirmed")) and apply_selection
        minimum_session = _truth(body.get("minimum_session")) or illness_recovery
        minimum_include_main = (
            _truth(body.get("minimum_include_main"))
            and minimum_session
            and not illness_recovery
        )
        minimum_accessories_only = _truth(body.get("minimum_accessories_only"))
        # MOD-TECH-001 is a user request, so it only runs when explicitly asked for; selected
        # patterns narrow it to those movement patterns, and an empty list means main work.
        technique_throttle = _truth(body.get("technique_throttle"))
        raw_patterns = body.get("technique_throttle_pattern")
        if isinstance(raw_patterns, list):
            # An empty string is the UI's "All lifts (main work)" choice. Keep one sentinel
            # so it can be combined with named patterns; only an empty list is the default.
            technique_patterns = list(dict.fromkeys(
                str(value).strip() for value in raw_patterns
            ))
            if technique_patterns == [""] or not technique_patterns:
                technique_patterns = None
        elif isinstance(raw_patterns, str):
            technique_patterns = raw_patterns.strip() or None
        else:
            technique_patterns = None
        target_minutes = _web_minimum_target(
            body.get("target_minutes"),
            minimum_session=minimum_session or minimum_accessories_only,
        )
        if accessory_fallback:
            minimum_session = True
            minimum_accessories_only = True
            target_minutes = choice.target_minutes
        top_set_raw = body.get("top_set_intent")
        if top_set_raw in (None, ""):
            top_set_intent = None
        elif isinstance(top_set_raw, str) and top_set_raw in (
            "off", "preferred", "required"
        ):
            top_set_intent = top_set_raw
        else:
            raise FieldError(
                "top_set_intent must be off, preferred or required",
                {"top_set_intent": "must be off, preferred or required"},
            )
        # --- deload gate state, resolved before the build ---
        # The ledger-facing state (event identity, deferral spending,
        # the owner's answer) is adapter work; the build derives the
        # trigger/scope itself under the issuance presentation, before
        # minimum session and final validation (issue #125).
        resolved = settings_profile.feature_settings(conn, for_date)
        scheduled = rust_deload.scheduled_event(
            conn, for_date, config=resolved.deload
        )
        decision_request = body.get("scheduled_deload_decision")
        decision_id = scheduled.owner_decision_id if scheduled is not None else None
        # One identity per build: this request is a distinct issuance, which is what makes a
        # deferral from an earlier one ask again.
        request_issuance_id = uuid.uuid4().hex
        # A deferral taken from the standing card (no prescription yet) is spent by this
        # issuance: the question does not come back until the one after it.
        scheduled = deload_feature.consume_unissued_deferral(
            conn, scheduled, issuance_id=request_issuance_id
        )
        owner_decision, pending_decision_write = _web_scheduled_decision(
            scheduled, decision_request, request_issuance_id
        )
        # An accepted scheduled decision applies the full deload and subsumes a local reactive
        # scope; only one decision reaches the reducer, so the overlap cannot compound. This
        # build is a fresh issuance (minted above), so a deferral asks again here; the same
        # rule the programme header and the nudge use. Both are derived in
        # the build from this context: the owner's answer rides as the
        # pending overlay because its ledger write lands after the build.
        deload_context = deload_feature.DeloadContext(
            presentation="issuance",
            issuance_id=request_issuance_id,
            pending_owner_decision=(
                owner_decision if pending_decision_write is not None else None
            ),
            pending_event_id=(
                scheduled.event_id
                if pending_decision_write is not None and scheduled is not None
                else None
            ),
        )
        # --- single deterministic build ---
        prescription = build_prescription(
            conn, for_date=for_date, session_type=session_type,
            apply_selection=apply_selection,
            selection_confirmed=selection_confirmed,
            # A recovery choice is stated as itself below, never as a minimum request.
            minimum_session=(
                _truth(body.get("minimum_session")) or accessory_fallback
            ),
            minimum_target_minutes=target_minutes,
            minimum_include_main=minimum_include_main,
            minimum_accessories_only=minimum_accessories_only,
            illness_recovery=illness_recovery,
            deload_context=deload_context,
            technique_throttle=technique_throttle,
            technique_throttle_pattern=technique_patterns,
            drop_confirmed=_truth(body.get("drop_confirmed")),
            top_set_intent=top_set_intent,
        )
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
                        "requested_session_type": "auto",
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
        if illness_recovery:
            prescription = dataclasses.replace(
                prescription,
                warnings=prescription.warnings + (
                    "MOD-ILL-001: illness recovery session "
                    f"(episode from {illness_state['started_on']}); "
                    "reduced volume, no top set",
                ),
                notes={
                    **prescription.notes,
                    "illness": {
                        "rule": "MOD-ILL-001",
                        "recovery": True,
                        "started_on": illness_state["started_on"],
                    },
                },
            )
        if pending_decision_write is not None and scheduled is not None:
            issue_id, request = pending_decision_write
            try:
                decision_id = deload_feature.record_scheduled_decision(
                    conn,
                    event=scheduled,
                    decision=request["decision"],
                    expected_decision_id=request["expected_decision_id"],
                    operation_id=request["operation_id"],
                    issuance_id=issue_id,
                    decided_at=datetime.datetime.now(datetime.UTC).isoformat(),
                )
            except deload_feature.ScheduledDeloadDecisionError as exc:
                raise FieldError(str(exc), {"decision": str(exc)}) from exc
        payload = prescription_dict(prescription)
        suggestion_note = prescription.notes.get("deload_suggestion") or {}
        payload["scheduled_deload"] = (
            {
                "event_id": scheduled.event_id,
                "decision_id": decision_id,
                "reason": suggestion_note.get("reason") or scheduled.reason,
                "window_starts_on": scheduled.window_starts_on,
                "window_ends_on": scheduled.window_ends_on,
                "owner_decision": owner_decision,
            }
            if scheduled is not None else None
        )
        # Shaping overrides make this an exploratory/what-if build: it must not
        # supersede the plan the phone already holds. Only a default build (an
        # explicit session type and illness decisions still count as default —
        # they are the day's actual decision, not a what-if) is published as the
        # shared live plan. The accessory fallback is system-chosen, not a user
        # override, so it still publishes.
        build_inputs: dict[str, Any] = {
            "requested_session_type": str(requested_type or "auto"),
            "session_type": session_type,
            "apply_selection": apply_selection,
            "selection_confirmed": selection_confirmed,
            "minimum_session": minimum_session,
            "minimum_target_minutes": target_minutes,
            "minimum_include_main": minimum_include_main,
            "minimum_accessories_only": minimum_accessories_only,
            "technique_throttle": technique_throttle,
            "technique_throttle_pattern": technique_patterns,
            "drop_confirmed": _truth(body.get("drop_confirmed")),
            "top_set_intent": top_set_intent,
            "illness_recovery": illness_recovery,
            "illness_ack": illness_ack,
            "accessory_fallback": accessory_fallback,
        }
        shaping_override = not accessory_fallback and (
            apply_selection
            or (minimum_session and not illness_recovery)
            or minimum_accessories_only
            or technique_throttle
            or target_minutes is not None
            or top_set_intent is not None
            or build_inputs["drop_confirmed"]
        )
        if (
            plan_validity.london_today().isoformat() == for_date
            and not shaping_override
            and not any(
                str(issue).startswith("CONSTRAINT_VETO:")
                for issue in payload.get("issues") or []
            )
            and not (
                (payload.get("notes") or {})
                .get("resolver", {})
                .get("pending_ratings")
            )
        ):
            issued = plan_amendments.publish_web_plan(
                conn, payload,
                requested_session_type=str(requested_type or "auto"),
                build_inputs=build_inputs,
            )
            if issued is not None:
                payload["issued_plan_id"] = issued["issued_plan_id"]
                payload["execution_id"] = issued["execution_id"]
        return payload

    def _review_sheet(self, conn, session: str) -> dict:
        """Read-only historical rubric sheet.

        The rubric is a retired diagnostic (DEC-EVAL-09): nothing is re-scored here. The engine
        values are the `rubric_score` rows persisted when the session was completed, and the
        human marks are the latest `rubric_mark` rows. A session completed after the retirement
        has no critique and returns no items.
        """
        facts = build_facts(conn, session)
        critique_row = conn.execute(
            "SELECT critique_id FROM critique WHERE session_id = ? "
            "ORDER BY created_at DESC LIMIT 1",
            (session,),
        ).fetchone()
        critique_id = critique_row["critique_id"] if critique_row is not None else None
        engine: dict[str, dict] = {}
        if critique_id is not None:
            for row in conn.execute(
                "SELECT item, score, weight, measurable, evidence_refs, rule_ids "
                "FROM rubric_score WHERE critique_id = ? ORDER BY score_id",
                (critique_id,),
            ):
                engine[str(row["item"])] = {
                    "score": row["score"],
                    "weight": row["weight"],
                    "measurable": bool(row["measurable"]),
                    "rules": json.loads(row["rule_ids"] or "[]"),
                    "evidence_count": len(json.loads(row["evidence_refs"] or "[]")),
                }
        marks = {
            str(row["item"]): row
            for row in queries.latest_rubric_marks(conn)
            if str(row["session_id"]) == session
        }
        workout_data = workout.get(conn, session)
        return {
            "session": session,
            "read_only": True,
            "critique_id": critique_id,
            "workout": ({
                "workout_id": workout_data["workout_id"],
                "plan_modified": workout_data.get("plan_modified"),
                "comparison": workout_data.get("comparison"),
                "original_comparison": workout_data.get("original_comparison"),
            } if workout_data else None),
            "occurred_on": facts.occurred_on,
            "session_type": facts.session_type,
            "week": facts.week,
            "week_cost": facts.week_cost,
            "confidence": (
                str(next(iter(marks.values()))["confidence"]) if marks else "unknown"
            ),
            "feedback": queries.session_feedback(conn, session),
            "form_context": form_assessment_feature.review_context(conn, session),
            "items": [
                {
                    "key": key,
                    "score": value["score"],
                    "measurable": value["measurable"],
                    "weight": value["weight"],
                    "rules": value["rules"],
                    "evidence_count": value["evidence_count"],
                    "existing": (marks[key]["score"] if key in marks else None),
                }
                for key, value in engine.items()
            ],
        }

    def _edit_history(self, conn, session: str, body: dict) -> dict:
        sets = body.get("sets")
        if not isinstance(sets, list):
            raise ValueError("sets must be a list")
        # A correction must not introduce an unknown exercise id into the clean-set store,
        # and a manually changed set must satisfy the same reps/RIR bounds as the logger.
        detail = history.detail(conn, session)
        existing = {int(row["set_id"]): row for row in (detail.get("sets") or [])}
        for index, item in enumerate(sets):
            if not isinstance(item, dict):
                continue
            validation.exercise_id(item.get("exercise_id"), f"sets[{index}].exercise_id")
            old = None
            if item.get("set_id") not in (None, ""):
                try:
                    old = existing.get(int(item["set_id"]))
                except (TypeError, ValueError):
                    old = None
            try:
                reps = None if item.get("reps") in (None, "") else int(item["reps"])
                rir = None if item.get("rir") in (None, "") else int(item["rir"])
            except (TypeError, ValueError) as exc:
                raise FieldError(
                    f"set {index + 1}: reps and RIR must be integers",
                    {f"sets[{index}].reps": "must be an integer"},
                ) from exc
            unchanged = old is not None and reps == old.get("reps") and rir == old.get("rir")
            if unchanged:
                continue
            if reps is None:
                raise FieldError(
                    f"set {index + 1}: reps are required",
                    {f"sets[{index}].reps": "required"},
                )
            if reps < 0:
                raise FieldError(
                    f"set {index + 1}: reps cannot be negative",
                    {f"sets[{index}].reps": "must be non-negative"},
                )
            if rir is not None and not 0 <= rir <= 6:
                raise FieldError(
                    f"set {index + 1}: RIR must be 0-6",
                    {f"sets[{index}].rir": "must be 0-6"},
                )
        productivity = body.get("productivity")
        if productivity in (None, ""):
            productivity = None
        else:
            try:
                productivity = int(productivity)
            except (TypeError, ValueError) as exc:
                raise FieldError(
                    "productivity must be 1-5", {"productivity": "must be 1-5"}
                ) from exc
            if not 1 <= productivity <= 5:
                raise FieldError(
                    "productivity must be 1-5", {"productivity": "must be 1-5"}
                )
        return history.edit_session(
            conn, session, sets=sets,
            forms=body.get("forms"),
            session_rpe=body.get("session_rpe"),
            duration_min=body.get("duration_min"),
            productivity=productivity,
            notes=body.get("notes"),
            reason=body.get("reason"),
        )

    def _set_illness(self, conn, body: dict) -> dict:
        day = str(body.get("date") or datetime.date.today().isoformat())
        action = str(body.get("action") or "")
        if action == "start":
            illness_feature.start(conn, day, note=body.get("note") or None)
        elif action == "end":
            illness_feature.end(conn, day, note=body.get("note") or None)
        else:
            raise ValueError("action must be start or end")
        return {"illness": illness_feature.state(conn, day)}

    def _e1rm_overrides(self, conn, exercise_id: str) -> dict:
        """One lift's override ledger with status; the full state build is not needed here.

        Withdrawals are tombstone rows, so the dialog needs the ledger status rather than the
        raw override rows: a withdrawn override must not read as the override in force.
        """
        today = datetime.date.today().isoformat()
        return {
            "exercise_id": exercise_id,
            "e1rm_overrides": [
                row.as_dict()
                for row in e1rm_override_ledger_feature.build(conn, on_date=today)
                if row.exercise_id == exercise_id
            ],
        }

    def _vbt_status(self, conn, on_date: str | None = None) -> dict:
        """Read-only current VBT calibration, window coverage and policy status."""
        from strength_coach.utils import exercises

        day = on_date or datetime.date.today().isoformat()
        from strength_coach.prescribe.resolver_settings import ResolverSettings

        resolved = settings_profile.feature_settings(conn, day)
        settings = resolved.vbt
        resolver = ResolverSettings.load(conn, day)
        taxonomy = exercises.taxonomy().entities
        cutoff = (
            datetime.date.fromisoformat(day)
            - datetime.timedelta(days=settings.window_days)
        ).isoformat()
        if resolver.rust_enabled:
            from strength_coach.prescribe import rust_export, rust_prescriber

            # Status needs only the target ladder: export the narrow VBT rows
            # and policies instead of building a full resolver document.
            vbt_document = rust_export.build_vbt_document(
                conn, for_date=day, features=resolved, taxonomy=taxonomy,
            )
            payload = rust_prescriber.run_rust_vbt_cli(
                resolver.rust_cli_path,
                resolver.rust_timeout_seconds,
                vbt_document,
            )
            calibration = payload.get("vbt") if isinstance(payload, Mapping) else None
            result = rust_prescriber.vbt_result_from_calibration(
                calibration if isinstance(calibration, Mapping) else {}
            )
            if result is None:
                raise RuntimeError("rust resolver VBT calibration output is missing")
            total_sets, recent_sets = queries.clean_set_counts(
                conn, end=day, since=cutoff,
            )
        else:
            context = RuleContext.from_store(conn, end=day)
            result = vbt_calibration.calibrate_recent(
                context.sets,
                day,
                window_days=settings.window_days,
                params=settings.calibration_params(),
            )
            total_sets = int(len(context.sets))
            recent_sets = (
                int((context.sets["date"] >= pd.Timestamp(cutoff)).sum())
                if not context.sets.empty else 0
            )
        rows = []
        for exercise_id, rep in sorted(
            {(str(t.exercise_id), int(t.rep_count)) for t in result.targets}
        ):
            target = result.lookup(exercise_id, rep)
            if target is None:
                continue
            start = target.window_start
            rows.append({
                "exercise_id": exercise_id,
                "display": taxonomy.get(exercise_id, {}).get("display", exercise_id),
                "rep_count": rep,
                "scope": target.scope,
                "fit_method": target.fit_method,
                "n_sets": target.n_sets,
                "n_sessions": target.n_sessions,
                "window_start": start,
                "fallback": bool(start and start < cutoff),
                "median_mps": target.velocity_median,
                "low_mps": target.velocity_low,
                "high_mps": target.velocity_high,
                "load_min": target.load_min,
                "load_max": target.load_max,
                "rir_low": target.rir_band[0],
                "rir_high": target.rir_band[1],
            })
        params = settings.calibration_params()
        row = settings_profile.latest(conn, day)
        return {
            "date": day,
            "window_days": settings.window_days,
            "effective_from": row["effective_from"] if row else None,
            "profile_id": row["profile_id"] if row else None,
            "recent_sets": recent_sets,
            "total_sets": total_sets,
            "policy": settings.policy(),
            "targets": rows,
            "method": {
                "version": vbt_calibration.METHOD_VERSION,
                "k": params.k,
                "min_relative_spread": params.min_relative_spread,
                "reps_min": params.reps_min,
                "reps_max": params.reps_max,
                "min_distinct_reps": params.min_distinct_reps,
                "fit_rir_low": params.fit_rir_low,
                "fit_rir_high": params.fit_rir_high,
                "min_fit_r2": vbt_calibration.MIN_FIT_R2,
                "default_rir_low": settings.target_rir_low,
                "default_rir_high": settings.target_rir_high,
                "per_exercise_rir": {
                    key: list(value)
                    for key, value in rir_mod.PER_EXERCISE_RIR_TARGET.items()
                },
                "unreliable": sorted(settings.unreliable_exercises),
            },
        }

    def _state(self, conn) -> dict:
        today = datetime.date.today().isoformat()
        block_week, core_context = _programme_block_week(conn, today)
        constraints = []
        for row in queries.athlete_constraints(conn):
            data = dict(row)
            # JSON columns are stored as text; the browser needs arrays, not strings.
            for key in ("forbidden_patterns", "forbidden_exercises"):
                try:
                    data[key] = json.loads(data.get(key) or "[]")
                except (TypeError, ValueError):
                    data[key] = []
            constraints.append(data)
        # Ended chains stay visible: the athlete can see what they replaced, not a silent gap.
        current_ids = {row["constraint_id"] for row in constraints}
        ended_constraints = [
            {key: row[key] for key in (
                "constraint_id", "kind", "region", "severity", "since", "settled_on",
                "evidence", "supersedes_constraint_id", "retired", "created_at",
            )}
            for row in queries.athlete_constraint_history(conn)
            if row["constraint_id"] not in current_ids
        ]
        profile = dict(queries.athlete_profile(conn) or {}) or None
        symptoms = queries.symptom_entries(conn)
        resolved = settings_profile.feature_settings(conn, today)
        local_deloads, local_deload_evaluation = rust_deload.local_state(
            conn, today, config=resolved.deload,
            injury_config=resolved.injuries,
        )
        return {
            "profile": profile,
            "constraints": constraints,
            "ended_constraints": ended_constraints,
            "suitability": queries.exercise_suitability(conn),
            "symptoms": symptoms[-10:],
            "attributed_symptoms": [
                row for row in symptoms if row.get("attributed_session_id")
            ],
            "e1rm_overrides": queries.e1rm_overrides(conn),
            "e1rm_override_ledger": [
                row.as_dict()
                for row in e1rm_override_ledger_feature.build(conn, on_date=today)
            ],
            "declared_breaks": breaks_feature.as_dict(breaks_feature.all_breaks(conn)),
            "block_week": block_week,
            "injury_signal": injury_signal.compute(
                conn, today, ramp_week=block_week, core_context=core_context
            ).as_dict(),
            # Symptom-driven regional deloads that are active today. Dormant unless a region
            # sets policy.deload in config/injuries.v1.yaml (DEC-SYMPTOM-06).
            "local_deloads": local_deloads,
            "local_deload_evaluation": local_deload_evaluation,
            # Canonical choices for the athlete forms. The browser must not own these lists.
            "options": options_mod.canonical_options(),
        }

    def _longevity_assessment(
        self,
        conn,
        as_of: str | None = None,
        *,
        include_tiz: bool = False,
        include_patterns: bool = False,
    ) -> dict:
        """The deterministic longevity block shared by the browser and phone routes.

        The arithmetic lives in `features/cardio_metrics.adequacy`; this only supplies the two
        blocks that belong to the programme rather than to cardio. A budget read that fails must
        not take the cardio endpoint down, so the blocks are omitted and named as missing.
        """
        patterns = None
        sessions_remaining = None
        if include_patterns:
            day = as_of or datetime.date.today().isoformat()
            try:
                headroom = volume_budget_mod.headroom(conn, day)
                patterns = headroom
                sessions_remaining = headroom.get("sessions_remaining")
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                # The budget is a programme read; it must not take the cardio endpoint down.
                # Not silent: the assessment reports no patterns, and the log names the reason.
                LOGGER.warning("longevity patterns unavailable: %s", exc)
                patterns = None
                sessions_remaining = None
        return cardio_metrics.assessment(
            conn,
            as_of=as_of,
            include_tiz=include_tiz,
            patterns=patterns,
            sessions_remaining=sessions_remaining,
        )

    def _ios_activity_summary(
        self,
        conn,
        weeks: int,
        as_of: str | None = None,
        *,
        include_tiz: bool = False,
        include_patterns: bool = False,
    ) -> dict:
        """The same numbers the web panel shows, behind device authentication.

        The phone must not call the unauthenticated browser route, so this is a thin wrapper over
        the same computation, plus the few recent workouts the overview lists.
        """
        return {
            "summary": cardio_metrics.activity_summary(conn, weeks=weeks, as_of=as_of),
            "assessment": self._longevity_assessment(
                conn, as_of,
                include_tiz=include_tiz,
                include_patterns=include_patterns,
            ),
            "recent": self._recorded_workouts(conn, 5)["workouts"],
        }

    def _recorded_workouts(self, conn, limit: int) -> dict:
        """Imported activity for the web panel, with its visibility state."""
        hidden = cardio.hidden_workout_ids(conn)
        rows = conn.execute(
            """
            SELECT w.external_workout_id, w.activity_type, w.started_at, w.duration_s,
                   w.source_name, w.avg_mets, w.srpe,
                   (SELECT l.session_id FROM workout_link l
                     WHERE l.external_workout_id = w.external_workout_id AND l.action = 'link'
                       AND NOT EXISTS (SELECT 1 FROM workout_link u WHERE u.action = 'unlink'
                                       AND u.supersedes_id = l.link_id)
                     ORDER BY l.rowid DESC LIMIT 1) AS session_id
            FROM external_workout w
            ORDER BY w.started_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return {
            "workouts": [
                {
                    "id": row["external_workout_id"],
                    "activity": (row["activity_type"] or "").replace(
                        "HKWorkoutActivityType", ""
                    ),
                    "started_at": row["started_at"],
                    "minutes": round(int(row["duration_s"]) / 60),
                    "source": row["source_name"],
                    "avg_mets": row["avg_mets"],
                    "srpe": row["srpe"],
                    "session_id": row["session_id"],
                    "hidden": row["external_workout_id"] in hidden,
                }
                for row in rows
            ]
        }

    def _set_workout_visibility(self, conn, body: dict) -> dict:
        workout_id = str(body.get("workout_id") or "")
        hidden = body.get("hidden")
        if not isinstance(hidden, bool):
            raise FieldError("hidden must be true or false")
        with db.transaction(conn):
            cardio.set_visibility(
                conn,
                external_workout_id=workout_id,
                hidden=hidden,
                reason=body.get("reason"),
            )
            trigger(conn, JOB_CARDIO_LINK)
        return {"workout_id": workout_id, "hidden": hidden}

    def _selection(self, conn, day: str, session_type: str | None,
                   include_different: bool = False) -> dict:
        resolved = (
            schedule_mod.next_session_type(conn, day)
            if session_type in (None, "", "auto") else str(session_type)
        )
        rows = selection_mod.select(
            conn, None, day, resolved,
            include_different=include_different,
        )
        return {
            "on_date": day,
            "session_type": resolved,
            "slots": selection_mod.as_dict(rows),
        }

    def _volume(self, conn, day: str | None = None, weeks: int = 4,
                accounting: str | None = None) -> dict:
        if accounting not in (None, "hard", "effective"):
            raise FieldError(
                "accounting must be hard or effective",
                {"accounting": "must be hard or effective"},
            )
        on_date = day or datetime.date.today().isoformat()
        context = RuleContext.from_store(conn, end=on_date)
        cfg = settings_profile.feature_settings(conn, on_date).volume
        cfg = replace(cfg, window_weeks=weeks)
        if accounting is not None:
            cfg = replace(cfg, set_accounting=accounting)
        from strength_coach.prescribe.resolver_settings import ResolverSettings

        rust_enabled = ResolverSettings.load(conn, on_date).rust_enabled
        report = volume_feature.compute(
            context.sets,
            on_date=on_date,
            config=cfg,
            judge_landmarks=not rust_enabled,
        )
        if rust_enabled:
            from strength_coach.prescribe import rust_volume

            core = rust_volume.read_only_volume_facts(conn, on_date)
            landmark_rows = {
                str(row.get("group")): row
                for row in core.get("under_mev") or []
                if isinstance(row, dict)
            }
            for pattern in report.get("patterns") or []:
                fact = landmark_rows.get(str(pattern.get("group") or pattern.get("pattern")))
                if fact is None:
                    continue
                pattern["status"] = fact.get("status", pattern.get("status"))
                pattern["group_average"] = fact.get("average_sets")
                pattern["mev"] = fact.get("mev")
            for group in report.get("groups") or []:
                fact = landmark_rows.get(str(group.get("group")))
                if fact is not None:
                    group["average"] = fact.get("average_sets", group.get("average"))
                    group["effective_average"] = fact.get(
                        "average_sets", group.get("effective_average")
                    )
                    group["status"] = fact.get("status")
            report["weekly_budget"] = core.get("weekly_volume")
            report["under_mev"] = core.get("under_mev")
        heavy_cfg = heavy_spinal.HeavySpinalConfig.load()
        heavy_cfg = heavy_spinal.HeavySpinalConfig(
            window_weeks=weeks, rir_max=heavy_cfg.rir_max,
            source_path=heavy_cfg.source_path,
        )
        report["heavy_spinal"] = heavy_spinal.compute(
            context.sets, on_date=on_date, config=heavy_cfg
        )
        return {"on_date": on_date, "window_weeks": weeks, **report}

    def _exposure(self, conn, day: str) -> dict:
        """Rolling exposure report with Rust-owned decision facts flag-on."""
        from strength_coach.prescribe.resolver_settings import ResolverSettings

        if not ResolverSettings.load(conn, day).rust_enabled:
            return exposure_ratio_feature.compute(conn, day).as_dict()

        from strength_coach.prescribe import rust_volume

        facts = rust_volume.read_only_volume_facts(conn, day)["exposure"]
        cfg = exposure_ratio_feature.ExposureConfig.load()
        target = datetime.date.fromisoformat(day)
        acute_start, acute_end, chronic_start, chronic_end = exposure_ratio_feature._window(
            target, cfg
        )
        previous_start, previous_end, previous_chronic_start, previous_chronic_end = (
            exposure_ratio_feature._window(target - datetime.timedelta(days=7), cfg)
        )
        frame = queries.clean_sets(
            conn,
            start=min(chronic_start, previous_chronic_start).isoformat(),
            end=acute_end.isoformat(),
        )
        if not frame.empty:
            frame = frame[frame["is_working_set"]].copy()
        previous_ratio = exposure_ratio_feature._ratio(
            exposure_ratio_feature._count(frame, previous_start, previous_end, cfg),
            exposure_ratio_feature._count(
                frame, previous_chronic_start, previous_chronic_end, cfg
            ),
            cfg,
        )
        sessions = exposure_ratio_feature._sessions_in(frame, chronic_start, chronic_end)
        coverage = exposure_ratio_feature._coverage_in(frame, chronic_start, chronic_end)
        gap = exposure_ratio_feature._gap_days(frame, chronic_start, chronic_end)
        ratio = facts.get("ratio")
        chronic_hard = int(facts.get("chronic_hard_sets", 0))
        baseline = chronic_hard / (cfg.chronic_days / 7.0) if chronic_hard else 0.0
        signal = facts.get("signal")
        advisories = []
        if signal == "low" and previous_ratio is not None and previous_ratio <= cfg.low_ratio:
            advisories.append(
                "low exposure: the last two weeks are at or below "
                f"{cfg.low_ratio:g} of the preceding four-week average. This may reflect missed "
                "sessions, a deload or intentional rest; low exposure alone is not evidence of "
                "under-stimulation"
            )
        return {
            "on_date": target.isoformat(),
            "windows": {
                "acute": {"start": acute_start.isoformat(), "end": acute_end.isoformat()},
                "chronic": {"start": chronic_start.isoformat(), "end": chronic_end.isoformat()},
            },
            "acute_hard_sets": int(facts.get("acute_hard_sets", 0)),
            "chronic_hard_sets": chronic_hard,
            "baseline": round(baseline, 2),
            "ratio": None if ratio is None else round(float(ratio), 2),
            "previous_ratio": (
                None if previous_ratio is None else round(previous_ratio, 2)
            ),
            "coverage": round(coverage, 3),
            "sessions": sessions,
            "signal": signal,
            "active": signal in {"high", "low"},
            "abstain": facts.get("abstain") or [],
            "flags": {
                "gap_days": gap,
                "effort_max_rir": cfg.effort_max_rir,
                "high_ratio": cfg.high_ratio,
                "low_ratio": cfg.low_ratio,
                "min_sessions": cfg.min_sessions,
                "min_coverage": cfg.min_coverage,
            },
            "groups": facts.get("groups") or [],
            "advisories": advisories,
        }

    def _continuity(self, conn, day: str | None = None) -> dict:
        on_date = day or datetime.date.today().isoformat()
        from strength_coach.prescribe.resolver_settings import ResolverSettings

        if ResolverSettings.load(conn, on_date).rust_enabled:
            from strength_coach.prescribe import rust_continuity

            effective = settings_profile.feature_settings(conn, on_date).continuity
            return {
                "on_date": on_date,
                "allow_relax_fixed": effective.allow_relax_fixed,
                "calibration": rust_continuity.read_only_continuity(conn, on_date).as_dict(),
            }
        context = RuleContext.from_store(conn, end=on_date)
        thresholds = Thresholds.load()
        cfg = continuity_calibration.CalibrationConfig.load()
        report = continuity_calibration.compute(
            context.sets,
            short_days=thresholds.continuity_short_days,
            medium_days=thresholds.continuity_medium_days,
            long_days=thresholds.continuity_long_days,
            medium_multiplier=thresholds.continuity_medium_multiplier,
            long_multiplier=thresholds.continuity_long_multiplier,
            config=cfg,
        )
        return {
            "on_date": on_date,
            "allow_relax_fixed": cfg.allow_relax_fixed,
            "calibration": report.as_dict(),
        }

    def _fatigue(self, conn, day: str | None = None) -> dict:
        on_date = day or datetime.date.today().isoformat()
        return {
            "on_date": on_date,
            "models": fatigue_fitness_feature.as_dict(
                fatigue_fitness_feature.compute_cached(conn, on_date)
            ),
        }

    def _measurements(self, conn, query: dict | None = None) -> dict:
        query = query or {}
        metric = query.get("metric_key", [None])[0] or query.get("metric", [None])[0]
        since = query.get("from", [None])[0] or None
        until = query.get("to", [None])[0] or None
        for name, value in (("from", since), ("to", until)):
            if value is None:
                continue
            try:
                datetime.date.fromisoformat(str(value))
            except ValueError as exc:
                raise FieldError(
                    f"{name} must be YYYY-MM-DD", {name: f"{name} must be YYYY-MM-DD"}
                ) from exc
        if since and until and since > until:
            raise FieldError("from must not be after to", {"from": "must not be after to"})
        try:
            limit = int(query.get("limit", ["50"])[0])
            offset = int(query.get("offset", ["0"])[0])
        except (TypeError, ValueError) as exc:
            raise FieldError("limit and offset must be integers", {
                "limit": "must be an integer", "offset": "must be an integer",
            }) from exc
        try:
            page = measurements_feature.page(
                conn, metric_key=metric, since=since, until=until,
                limit=limit, offset=offset,
            )
        except ValueError as exc:
            raise FieldError(str(exc), {"limit": str(exc)}) from exc
        return {"summary": measurements_feature.summary(conn), **page}

    def _save_measurement(self, conn, body: dict) -> dict:
        metric = str(body.get("metric") or "").strip()
        try:
            measurements_feature.record(
                conn,
                metric_key=metric,
                value=cast(Any, body.get("value")),
                measured_on=body.get("date") or None,
                method=body.get("method") or None,
                note=body.get("note") or None,
            )
        except measurements_feature.MeasurementError as exc:
            text = str(exc)
            if "unknown measurement metric" in text:
                field = "metric"
            elif "date must" in text:
                field = "date"
            else:
                field = "value"
            raise FieldError(text, {field: text}) from exc
        except (TypeError, ValueError) as exc:
            raise FieldError("value must be a number", {"value": "must be a number"}) from exc
        return self._measurements(conn)

    def _programme(self, conn, body: dict) -> dict:
        return programme_payload(conn, body)

    def _save_profile(self, conn, body: dict) -> dict:
        current = dict(queries.athlete_profile(conn) or {})
        try:
            main_lift_policy = validation.choice(
                body.get("main_lift_policy") or current.get("main_lift_policy") or "preserve",
                ("preserve", "reduce", "drop"),
                "main_lift_policy",
            )
        except ValueError as exc:
            raise FieldError(str(exc), {"main_lift_policy": str(exc)}) from exc
        raw_max_minutes = body.get(
            "max_session_minutes", current.get("max_session_minutes")
        )
        try:
            max_session_minutes = _int_or_none(raw_max_minutes)
        except (TypeError, ValueError) as exc:
            raise FieldError(
                "max session minutes must be a positive integer",
                {"max_session_minutes": "must be a positive integer"},
            ) from exc
        if max_session_minutes is None or max_session_minutes <= 0:
            raise FieldError(
                "max session minutes is required",
                {"max_session_minutes": "set a positive number of minutes"},
            )
        block_start = body.get("block_start_date", current.get("block_start_date"))
        repositories.append_athlete_profile(
            conn,
            effective_from=str(body.get("effective_from") or datetime.date.today().isoformat()),
            competition_date=body.get("competition_date") or None,
            sessions_per_week_target=_int_or_none(body.get("sessions_per_week_target")),
            max_session_minutes=max_session_minutes,
            block_start_date=block_start or None,
            volume_budget_enabled=_truth(
                body.get("volume_budget_enabled", current.get("volume_budget_enabled", 0))
            ),
            main_lift_policy=main_lift_policy,
            # Absent from the body means "leave it alone": a profile edit must not silently
            # switch the exposure trim off (DEC-EXPOSURE-02).
            exposure_trim_enabled=(
                None if "exposure_trim_enabled" not in body
                else _truth(body.get("exposure_trim_enabled"))
            ),
        )
        return self._state(conn)

    def _rate_demand(self, body: dict) -> dict:
        """Write one demand rating to the git-ignored local overlay, then return the profile."""
        exercise_id = str(body.get("exercise_id") or "").strip()
        dimension = str(body.get("dimension") or "").strip()
        if body.get("clear"):
            catalogue = demands_feature.clear_claim(exercise_id, dimension)
        else:
            catalogue = demands_feature.set_claim(
                exercise_id, dimension, str(body.get("level") or ""),
                confidence=body.get("confidence"),
                reason=body.get("reason"),
                evidence=_list(body.get("evidence")),
            )
        return {
            "exercise_id": exercise_id,
            "digest": catalogue.digest,
            "overlay": catalogue.overlay_path is not None,
            "demands": {
                "rated": catalogue.in_scope_rated(exercise_id),
                "dimensions": catalogue.profile(exercise_id),
            },
        }

    def _save_constraint(self, conn, body: dict) -> dict:
        supersedes = body.get("supersedes_constraint_id")
        if supersedes in ("", None):
            supersedes = None
        else:
            try:
                supersedes = int(supersedes)
            except (TypeError, ValueError) as exc:
                raise FieldError(
                    "supersedes_constraint_id must be a constraint id",
                    {"supersedes_constraint_id": "must be a constraint id"},
                ) from exc
        kind = _field_call(
            validation.choice, "kind",
            body.get("kind"), athlete_state.CONSTRAINT_KINDS, "kind",
        )
        region = _field_call(validation.region, "region", body.get("region"))
        severity = _field_call(
            validation.choice, "severity",
            body.get("severity") or "monitor", athlete_state.SEVERITIES, "severity",
        )
        forbidden_patterns = _field_call(
            validation.list_choice, "forbidden_patterns",
            _list(body.get("forbidden_patterns")),
            exercises.canonical_patterns(),
            "forbidden_patterns",
        )
        forbidden_exercises = _field_call(
            validation.exercise_ids, "forbidden_exercises",
            _list(body.get("forbidden_exercises")), "forbidden_exercises",
        )
        try:
            repositories.append_athlete_constraint(
                conn,
                kind=kind,
                region=region,
                severity=severity,
                forbidden_patterns=forbidden_patterns,
                forbidden_exercises=forbidden_exercises,
                rom_limit=body.get("rom_limit") or None,
                since=body.get("since") or None,
                settled_on=body.get("settled_on") or None,
                evidence=body.get("evidence") or None,
                supersedes=supersedes,
            )
        except ValueError as exc:
            raise FieldError(str(exc), {"supersedes_constraint_id": str(exc)}) from exc
        return self._state(conn)

    def _retire_constraint(self, conn, body: dict) -> dict:
        try:
            constraint_id = int(cast(Any, body.get("constraint_id")))
        except (TypeError, ValueError) as exc:
            raise FieldError(
                "constraint_id is required", {"constraint_id": "required"}
            ) from exc
        try:
            repositories.retire_athlete_constraint(
                conn, constraint_id, evidence=body.get("evidence") or None
            )
        except ValueError as exc:
            raise FieldError(str(exc), {"constraint_id": str(exc)}) from exc
        return self._state(conn)

    def _resolver_dwell(self, conn) -> dict:
        """The mutable dwell counters plus the target in force (DEC-RESOLVER-15)."""
        from strength_coach.features import dwell
        from strength_coach.prescribe.resolver_settings import ResolverSettings

        settings = ResolverSettings.load(conn, datetime.date.today().isoformat())
        return {"counts": dwell.counts(conn), "target": settings.dwell_target}

    def _save_resolver_dwell(self, conn, body: dict) -> dict:
        from strength_coach.features import dwell

        exercise_id = _field_call(
            validation.exercise_id, "exercise_id", body.get("exercise_id")
        )
        try:
            count = int(cast(Any, body.get("count")))
        except (TypeError, ValueError) as exc:
            raise FieldError(
                "count must be a non-negative integer",
                {"count": "must be a non-negative integer"},
            ) from exc
        if count < 0:
            raise FieldError(
                "count must be a non-negative integer",
                {"count": "must be a non-negative integer"},
            )
        dwell.set_count(conn, exercise_id, count)
        return self._resolver_dwell(conn)

    def _save_suitability(self, conn, body: dict) -> dict:
        exercise_id = _field_call(
            validation.exercise_id, "exercise_id", body.get("exercise_id")
        )
        rated_on = str(body.get("rated_on") or datetime.date.today().isoformat())
        try:
            datetime.date.fromisoformat(rated_on)
        except ValueError as exc:
            raise FieldError(
                "rated_on must be YYYY-MM-DD", {"rated_on": "must be YYYY-MM-DD"}
            ) from exc
        # Absent or null fields take the athlete-facing defaults: can do yes, will do yes
        # (won't-do false), feels bad no. Explicit values still use the normal truth parser.
        can_do = True if body.get("can_do") is None else _truth(body["can_do"])
        will_do = True if body.get("will_do") is None else _truth(body["will_do"])
        feels_bad = False if body.get("feels_bad") is None else _truth(body["feels_bad"])
        note = body.get("note") or None

        def same_rating(row: dict) -> bool:
            return (
                (bool(row["can_do"]), bool(row["will_do"]), bool(row["feels_bad"]))
                == (can_do, will_do, feels_bad)
                and (row.get("note") or None) == note
            )

        def conflict() -> FieldError:
            # One row per exercise/day is the schema and the append-only history rule; the
            # resolver preview's inline buttons can otherwise send the same rating twice (a
            # double click) or try to change the day's record. Neither may be a 500.
            return FieldError(
                f"{exercise_id} is already rated for {rated_on}; "
                "exercise suitability keeps one rating per day, so this change was not "
                "saved. Record a different rating on a later date.",
                {"rated_on": "already rated on this date"},
            )

        existing = queries.suitability_on(conn, exercise_id, rated_on)
        if existing is not None:
            if same_rating(existing):
                return self._state(conn)
            raise conflict()
        try:
            repositories.append_exercise_suitability(
                conn,
                exercise_id=exercise_id,
                rated_on=rated_on,
                can_do=can_do,
                will_do=will_do,
                feels_bad=feels_bad,
                note=note,
            )
        except sqlite3.IntegrityError as exc:
            # Two requests can race between the read above and the insert. Re-read the
            # winner: an identical repeat is a success, a different one is the same conflict.
            existing = queries.suitability_on(conn, exercise_id, rated_on)
            if existing is not None and same_rating(existing):
                return self._state(conn)
            raise conflict() from exc
        return self._state(conn)

    def _breaks(self, conn, body: dict | None = None) -> dict:
        body = body or {}
        day = str(body.get("date") or datetime.date.today().isoformat())
        return {
            "breaks": breaks_feature.as_dict(breaks_feature.all_breaks(conn)),
            "active": breaks_feature.as_dict(breaks_feature.active_on(conn, day)),
        }

    def _save_break(self, conn, body: dict) -> dict:
        """Record a break through the same writer the CLI uses; nothing is edited later."""
        try:
            break_id = breaks_feature.record(
                conn,
                starts_on=str(body.get("starts_on") or "").strip(),
                ends_on=str(body.get("ends_on") or "").strip(),
                reason=str(body.get("reason") or "").strip(),
                note=body.get("note") or None,
            )
        except ValueError as exc:
            text = str(exc)
            if "starts_on" in text:
                field = "starts_on"
            elif "ends_on" in text:
                field = "ends_on"
            elif "reason" in text:
                field = "reason"
            else:
                field = "starts_on"
            raise FieldError(text, {field: text}) from exc
        return {"break_id": break_id, **self._breaks(conn)}

    def _cancel_break(self, conn, body: dict) -> dict:
        cancel_id = breaks_feature.cancel(
            conn, cast(int, _integer(body.get("break_id"))),
            note=body.get("note") or None,
        )
        return {"cancel_id": cancel_id, **self._breaks(conn)}

    def _save_e1rm(self, conn, body: dict) -> dict:
        exercise_id = _field_call(
            validation.exercise_id, "exercise_id", body.get("exercise_id")
        )
        try:
            kg = float(cast(Any, body.get("e1rm_kg")))
        except (TypeError, ValueError) as exc:
            raise FieldError("e1rm_kg must be a number", {"e1rm_kg": "must be a number"}) from exc
        if kg <= 0:
            raise FieldError(
                "a positive e1rm_kg is required", {"e1rm_kg": "must be positive"}
            )
        repositories.append_e1rm_override(
            conn,
            exercise_id=exercise_id,
            e1rm_kg=kg,
            effective_from=str(body.get("effective_from") or datetime.date.today().isoformat()),
            expires_on=body.get("expires_on") or None,
            reason=body.get("reason") or None,
        )
        # The append response only needs the lift's refreshed rows: building the whole
        # state here made "Append e1RM" wait seconds for data the dialog never reads.
        return self._e1rm_overrides(conn, exercise_id)

    def _withdraw_e1rm(self, conn, body: dict) -> dict:
        """Append a dated tombstone; the override row itself is never deleted."""
        exercise_id = _field_call(
            validation.exercise_id, "exercise_id", body.get("exercise_id")
        )
        reason = str(body.get("reason") or "").strip()
        if not reason:
            raise FieldError(
                "a reason is required to withdraw an e1RM override",
                {"reason": "required"},
            )
        effective_from = str(
            body.get("effective_from") or datetime.date.today().isoformat()
        )
        try:
            datetime.date.fromisoformat(effective_from)
        except ValueError as exc:
            raise FieldError(
                "effective_from must be YYYY-MM-DD",
                {"effective_from": "must be YYYY-MM-DD"},
            ) from exc
        repositories.append_e1rm_withdrawal(
            conn,
            exercise_id=exercise_id,
            effective_from=effective_from,
            reason=reason,
        )
        return self._state(conn)

    def _save_symptom(self, conn, body: dict) -> dict:
        region = _field_call(validation.region, "region", body.get("region") or "low_back")
        try:
            level = int(cast(Any, body.get("level")))
        except (TypeError, ValueError) as exc:
            raise FieldError("level must be an integer 0-3", {"level": "must be 0-3"}) from exc
        if not 0 <= level <= 3:
            raise FieldError("symptom level must be 0-3", {"level": "must be 0-3"})
        day = str(body.get("date") or datetime.date.today().isoformat())
        try:
            datetime.date.fromisoformat(day)
        except ValueError as exc:
            raise FieldError("date must be YYYY-MM-DD", {"date": "must be YYYY-MM-DD"}) from exc
        timing = str(body.get("timing") or "pre_session")
        if timing not in symptom_attribution.TIMINGS:
            raise FieldError("invalid symptom timing", {"timing": "invalid timing"})
        # Description only: a character never decides anything (DEC-SYMPTOM-05). The list is
        # accepted as a JSON array or the UI's comma form, and validated against the one
        # vocabulary the CLI reads too.
        raw_characters = body.get("characters") or ()
        if isinstance(raw_characters, str):
            raw_characters = [part for part in raw_characters.split(",") if part.strip()]
        vocabulary = SymptomVocabulary.load()
        try:
            characters = vocabulary.validate_characters(raw_characters)
        except ValueError as exc:
            raise FieldError(str(exc), {"characters": str(exc)}) from exc
        try:
            side = vocabulary.validate_side(body.get("side"))
        except ValueError as exc:
            raise FieldError(str(exc), {"side": str(exc)}) from exc
        try:
            repositories.append_symptom(
                conn,
                logged_on=day,
                timing=timing,
                region=region,
                level=level,
                note=body.get("note") or None,
                attributed_session_id=(
                    body.get("attributed_session_id") or body.get("session")
                ),
                attributed_exercise_id=(
                    body.get("attributed_exercise_id") or body.get("exercise")
                ),
                onset_on=(
                    body.get("onset_on") or body.get("onset")
                    or body.get("attribution_onset")
                    or body.get("attribution_date")
                ),
                attribution_confidence=(
                    body.get("attribution_confidence") or body.get("confidence")
                ),
                side=side,
                characters=characters,
            )
        except symptom_attribution.AttributionError as exc:
            raise FieldError(str(exc), {exc.field: str(exc)}) from exc
        except ValueError as exc:
            # Vocabulary failures are input problems; do not surface them as a 500.
            raise FieldError(str(exc), {"characters": str(exc)}) from exc
        return self._state(conn)

    def _save_block(self, conn, body: dict) -> dict:
        current = queries.athlete_profile(conn)
        if current is None:
            raise FieldError("record an athlete profile first", {})
        block_date = str(body.get("date") or "").strip() or None
        if block_date is not None:
            try:
                datetime.date.fromisoformat(block_date)
            except ValueError as exc:
                raise FieldError("date must be YYYY-MM-DD", {"date": "must be YYYY-MM-DD"}) from exc
        if current["block_start_date"] and not _truth(body.get("force", False)):
            raise FieldError(
                "the block already started; tick reset to replace it",
                {"force": "tick to reset an existing block start"},
            )
        repositories.append_athlete_profile(
            conn,
            effective_from=datetime.date.today().isoformat(),
            competition_date=current["competition_date"],
            sessions_per_week_target=current["sessions_per_week_target"],
            max_session_minutes=current["max_session_minutes"],
            block_start_date=block_date,
            volume_budget_enabled=bool(current.get("volume_budget_enabled", 0)),
            main_lift_policy=current.get("main_lift_policy", "preserve"),
        )
        return self._state(conn)

    def _doc(self, name: str) -> dict:
        allowed = {entry["name"]: entry for entry in _docs()}
        # Links rendered from docs/ use the bare filename (e.g. REFERENCES.md); resolve those
        # against docs/ without making the URL depend on the current page.
        if name not in allowed and f"docs/{name}" in allowed:
            name = f"docs/{name}"
        if name not in allowed:
            raise KeyError(f"unknown document {name}")
        text = (ROOT / name).read_text(encoding="utf-8")
        return {
            "name": name,
            "title": allowed[name]["title"],
            "html": markdown.render(text, docs_root=ROOT, base_dir=(ROOT / name).parent),
        }

    def _doc_page(self, name: str) -> None:
        doc = self._doc(name)
        page = (
            "<!doctype html><meta charset='utf-8'><title>"
            + doc["title"] + "</title>"
            + "<link rel='stylesheet' href='/static/style.css'>"
            + "<main class='doc'><p><a href='/'>← back to coach</a></p>"
            + doc["html"] + "</main>"
        )
        self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")


def _session_metadata_revision(conn) -> tuple:
    """A revision of the derived session history the reference bundle reads.

    The bundle history is filtered by the sessions a series may use (queries.sessions reads
    voided, session_type, flags and occurred_on for the rolling window), so voiding a
    session, flipping its deload flag or correcting its date changes the history of every
    exercise trained in it while adding no workout_set or clean_set row. The counts and max
    ids in _reference_revision cannot see that, and the bundle used to stay fresh with a
    history its own data no longer supported.

    The aggregate half is one scan of a small table and catches the void/unvoid and edit
    paths, which all stamp updated_at/edited_at/voided_at. The digest is the exact content
    the history query reads, ordered by session id, so an equal-length correction (a type
    or date swapped for another of the same width) cannot hide. It is evaluated once per
    reference-bundle request -- the bundle is fetched at app start and on explicit refresh,
    not per set -- and hashing a few hundred short rows is well under a millisecond, so the
    robustness is worth it here and would not be in a per-set path.
    """
    row = conn.execute(
        """
        SELECT COUNT(*) AS sessions,
               COALESCE(SUM(voided), 0) AS voided,
               COALESCE(MAX(updated_at), '') AS newest_update,
               COALESCE(MAX(edited_at), '') AS newest_edit,
               COALESCE(MAX(voided_at), '') AS newest_void,
               group_concat(session_id) AS ids,
               group_concat(occurred_on) AS dates,
               group_concat(session_type) AS types,
               group_concat(flags) AS flags,
               group_concat(voided) AS voids
          FROM (SELECT session_id, occurred_on, session_type, flags, voided,
                       updated_at, edited_at, voided_at
                  FROM session ORDER BY session_id)
        """
    ).fetchone()
    digest = hashlib.sha256()
    for part in row[5:]:
        digest.update(str(part or "").encode("utf-8"))
        digest.update(b"|")
    return (
        int(row["sessions"] or 0),
        int(row["voided"] or 0),
        row["newest_update"],
        row["newest_edit"],
        row["newest_void"],
        digest.hexdigest(),
    )


def _reference_revision(conn) -> tuple:
    """A cheap, connection-stable fingerprint of the data the reference bundle reads.

    File metadata cannot be used here: opening the database in WAL mode can touch the WAL
    file, which made the bundle look stale immediately after its own build.
    """
    def scalar(sql: str) -> int:
        row = conn.execute(sql).fetchone()
        return int(row[0] or 0)

    return (
        scalar("SELECT COUNT(*) FROM workout_set"),
        scalar("SELECT COALESCE(MAX(set_id), 0) FROM workout_set"),
        scalar("SELECT COUNT(*) FROM clean_set"),
        scalar("SELECT COALESCE(MAX(set_id), 0) FROM clean_set"),
        scalar("SELECT COUNT(*) FROM workout_session"),
        _session_metadata_revision(conn),
        exercise_notes.revision(conn),
    )


def _reference_data_digest() -> str:
    """Digest of the exercise definitions the reference bundle is built from.

    The prescribe configuration bundle does not include the taxonomy, so an added or edited
    exercise changed nothing the bundle watched and the phone kept the old library forever.
    The taxonomy file is exactly what the bundle reads for an entry.
    """
    digest = hashlib.sha256()
    for candidate in (paths.taxonomy_yaml(),):
        source = Path(candidate)
        digest.update(source.read_bytes() if source.exists() else b"")
        digest.update(b"|")
    return digest.hexdigest()

def _reference_bundle_signal(db_path) -> tuple:
    """What makes the whole bundle stale: identity, data, configuration and the date.

    The indices are a contract with ReferenceBundleService: [1] is the logical data revision
    it compares before and after a build, [2] the configuration digest and [3] the server
    date an entry is keyed by. [4] is the session-history digest, appended rather than
    inserted so those indices keep their meaning; it is what invalidates entries when a
    session voided flag, flags, type or date moves without a set changing.
    [5] is the exercise-note digest: setup notes are athlete content, so editing one must
    refresh the phone's cached library without touching the training configuration digest.
    """
    with db.Store(db_path) as store:
        conn = store.connection
        revision = _reference_revision(conn)
        return (
            server_identity.server_id(conn),
            revision,
            _reference_data_digest(),
            datetime.date.today().isoformat(),
            revision[5][-1],
            revision[6],
        )


def create_server(db_path: str | Path | None = None, host: str = "127.0.0.1",
                  port: int = 8000) -> ThreadingHTTPServer:
    if db_path is None:
        db_path = db.default_db_path()
    handler = type("BoundHandler", (Handler,), {"db_path": db_path})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    # Assembled in the background: serve() starts the first build at boot, and a request
    # starts it lazily if it is not already running. Kept until the data or config moves.
    cast(Any, server).reference_bundle = reference_bundle_service.ReferenceBundleService(
        db_path, lambda: _reference_bundle_signal(db_path)
    )
    # R7: a build interrupted by the previous process is retried rather than failed — nothing
    # is published before the guarded publish, so the work can simply run again.
    with db.Store(db_path) as store:
        ios_workflow.reset_interrupted(store.connection)
        ios_workflow.prune_receipts(store.connection, ios_workflow.now_iso())
    ios_plan_worker.start_dispatcher(db_path, _CPU_JOB_SLOTS)
    return server


def serve(db_path: str | Path | None = None, host: str = "0.0.0.0", port: int = 8000,
          open_browser: bool = False) -> None:
    # A confirmed restore waits for the service restart so the replacement runs before this
    # new process opens SQLite or starts any background job. A failure is recorded for the UI
    # and must never keep the service from coming back up.
    restore_path = db.default_db_path() if db_path is None else db_path
    try:
        database_transfer.apply_pending_restore(restore_path)
    except Exception:
        LOGGER.exception("database restore startup hook failed")
    server = create_server(db_path, host=host, port=port)
    # Start the in-memory reference bundle while the server is still booting. A cold build
    # takes about a minute on the ODROID and the phone's first request only retries for
    # about a minute; starting it here keeps the phone off the cold path after a reboot.
    # A request that arrives before it is ready keeps the 503 bundle_building wait.
    try:
        cast(Any, server).reference_bundle.start()
    except Exception:
        LOGGER.exception("reference bundle warm start did not start")
    from strength_coach.scheduling import worker as job_worker

    try:
        job_worker.start_scheduler(db_path, _CPU_JOB_SLOTS)
    except Exception:
        LOGGER.exception("background job scheduler did not start")
    try:
        from strength_coach.intelligence.knowledge.allowlist import load_config as load_knowledge
        from strength_coach.intelligence.knowledge.index import start_background_index
        start_background_index(load_knowledge())
    except Exception:
        LOGGER.exception("knowledge index did not start")
    port = server.server_address[1]
    display_host = "127.0.0.1" if host in {"0.0.0.0", "::"} else host
    url = f"http://{display_host}:{port}/"
    print(
        f"strength-coach web bound {host}:{port} (home network, no authentication); "
        f"open {url}; Ctrl-C to stop"
    )
    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopping")
    finally:
        server.server_close()
        job_worker.stop_scheduler()

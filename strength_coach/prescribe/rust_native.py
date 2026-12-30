"""Native resolver-core shell loader and read-only deload adapter (#126).

Flag-on read-only surfaces (the programme header first) derive the
deload decision/preview from the Rust core through the PyO3
extension ``strength_resolver_native`` (``rust/resolver-py``,
built with maturin) instead of the Python helpers in
``features.deload``. The exporter still builds the one input
document; the core returns structured facts and the adapter
composes copy with the existing ``features.deload`` composers.

Owner decisions this module encodes:

* **Fail clear, never fall back.** With ``rust_resolver.enabled``
  on, a missing extension or a schema-version mismatch raises
  :class:`RustNativeError` naming the rebuild step. The CLI and
  the Python helpers are not consulted as a rescue; flag-off
  display paths keep using the Python helpers unchanged.
* **No invented configuration.** Policy stays in the resolved
  YAML the exporter already ships in the document; this module
  adds no settings of its own.

Build/deploy: ``rust/README.md`` ("Native shell (PyO3)").
"""

from __future__ import annotations

import importlib
import json
import sqlite3
from dataclasses import dataclass
from types import ModuleType
from typing import Any

from strength_coach.features import deload as deload_feature

#: Import name of the maturin-built extension module.
NATIVE_MODULE_NAME = "strength_resolver_native"

_REBUILD_HINT = (
    "build and install it into the server venv with maturin "
    "(rust/README.md, 'Native shell (PyO3)': "
    "`maturin develop --release -m rust/resolver-py/Cargo.toml` "
    "from the repository root, or build a wheel on the host and "
    "pip-install it), or disable the Rust resolver in "
    "Settings -> Resolver -> Rust resolver"
)


class RustNativeError(RuntimeError):
    """The native resolver extension is missing, stale or rejected input.

    ``code`` follows the prescribe error vocabulary
    (``prescribe/errors.py``) so machine boundaries classify it
    without parsing the message.
    """

    code = "input.dispatch"


def _expected_schema_version() -> int:
    # One definition: the exporter's document version. Imported
    # lazily so loading this module stays cheap for flag-off paths
    # that only need the error type.
    from strength_coach.prescribe import rust_export

    return int(rust_export.SCHEMA_VERSION)


def load_native() -> ModuleType:
    """Import the extension and verify its schema version.

    Raises :class:`RustNativeError` — with the rebuild step named —
    when the module is absent, is not the resolver shell, or was
    built against a different document schema version. There is
    no fallback: callers reach here only with the Rust resolver
    enabled.
    """
    try:
        module = importlib.import_module(NATIVE_MODULE_NAME)
    except ImportError as exc:
        raise RustNativeError(
            f"rust resolver is enabled but the native extension "
            f"{NATIVE_MODULE_NAME!r} is not installed ({exc}); {_REBUILD_HINT}"
        ) from exc
    schema_version = getattr(module, "schema_version", None)
    deload_json = getattr(module, "deload_json", None)
    if not callable(schema_version) or not callable(deload_json):
        raise RustNativeError(
            f"installed {NATIVE_MODULE_NAME!r} is not the resolver "
            f"native shell (schema_version/deload_json missing); {_REBUILD_HINT}"
        )
    try:
        reported = schema_version()
        if not isinstance(reported, int) or isinstance(reported, bool):
            raise TypeError(f"schema_version() returned {reported!r}")
        found = reported
    except Exception as exc:  # a broken build must fail clear, not crash oddly
        raise RustNativeError(
            f"native extension {NATIVE_MODULE_NAME!r} failed its "
            f"schema-version check ({exc}); {_REBUILD_HINT}"
        ) from exc
    expected = _expected_schema_version()
    if found != expected:
        raise RustNativeError(
            f"native extension {NATIVE_MODULE_NAME!r} speaks document "
            f"schema v{found} but the exporter writes v{expected}; "
            f"the extension is stale — {_REBUILD_HINT}"
        )
    return module


@dataclass(frozen=True)
class DeloadPreview:
    """Core-derived deload facts with adapter-composed copy.

    ``applied`` is the decision in force under the presentation
    (accepted scheduled, else reactive); ``suggestion`` is a
    presentable scheduled event not applied; ``scheduled`` is the
    due/deferred scheduled event whether or not it is applied or
    suggested, so standing-state surfaces can report a dismissed
    or deferred event and its owner decision. ``evaluation`` is
    the adapter note shape (``status``/``failures``/...), the same
    shape the flag-off diagnostics carry.
    """

    applied: deload_feature.DeloadDecision | None
    suggestion: deload_feature.DeloadDecision | None
    scheduled: deload_feature.DeloadDecision | None
    evaluation: dict[str, Any]


def deload_preview(
    conn: sqlite3.Connection,
    on_date: str,
    *,
    presentation: str = "issuance",
    session_type: str | None = None,
) -> DeloadPreview:
    """Derive the deload decision/preview for ``on_date`` in the core.

    Builds the exporter document for the next session type (the
    deload derivation reads the date, raw schedule/ledger rows,
    symptom rows and resolved policy, not the session's slots) and
    calls the native deload-only entry: no selection search runs
    and nothing is written. ``presentation`` is the adapter fact
    naming who asked (``features.deload.DELOAD_PRESENTATIONS``);
    standing-state surfaces use ``"issuance"`` without an issuance
    id, so a deferral in force is reported but not re-suggested.

    Every failure — missing/stale extension, exporter refusal,
    core input rejection — raises; there is no Python fallback.
    """
    from strength_coach.prescribe import rust_export, schedule

    module = load_native()
    resolved_type = session_type or schedule.next_session_type(conn, on_date)
    document = rust_export.build_document(
        conn,
        for_date=on_date,
        session_type=resolved_type,
        deload_context=deload_feature.DeloadContext(presentation=presentation),
    )
    payload = json.dumps(document, separators=(",", ":"), allow_nan=False)
    try:
        raw = module.deload_json(payload)
    except Exception as exc:
        raise RustNativeError(
            f"native deload derivation failed ({exc}); {_REBUILD_HINT}"
        ) from exc
    try:
        derived = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise RustNativeError(
            "native deload derivation returned unparseable output; "
            f"{_REBUILD_HINT}"
        ) from exc
    if not isinstance(derived, dict):
        raise RustNativeError(
            "native deload derivation returned a non-object document; "
            f"{_REBUILD_HINT}"
        )
    if derived.get("status") == "error":
        error = derived.get("error") or {}
        detail = error.get("message") or error.get("code") or "rejected"
        raise RustNativeError(
            f"resolver core rejected the deload document: {detail}"
        )
    applied_raw = derived.get("applied")
    suggestion_raw = derived.get("suggestion")
    scheduled_raw = derived.get("scheduled")
    return DeloadPreview(
        applied=(
            deload_feature.decision_from_outcome(applied_raw)
            if isinstance(applied_raw, dict) else None
        ),
        suggestion=(
            deload_feature.suggestion_decision_from_outcome(suggestion_raw)
            if isinstance(suggestion_raw, dict) else None
        ),
        scheduled=(
            deload_feature.suggestion_decision_from_outcome(scheduled_raw)
            if isinstance(scheduled_raw, dict) else None
        ),
        evaluation=(
            deload_feature.evaluation_note_from_outcome(derived.get("evaluation"))
            or {"status": None, "failures": []}
        ),
    )

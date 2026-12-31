"""One-shot read-only deload adapter (#126).

Flag-on read-only surfaces (the programme header first) derive the
deload decision/preview from the Rust core instead of the Python
helpers in ``features.deload``. The exporter builds the narrow
deload-only document (``rust_export.build_deload_document``: only the
raw rows and resolved policy the derivation reads); the same
``resolver-cli`` binary runs it in one-shot ``--deload-only`` mode,
which uses the same one-shot process runner as the prescription path.
This adapter composes copy with the existing ``features.deload``
composers.

Owner decisions this module encodes:

* **Fail clear, never fall back.** With ``rust_resolver.enabled`` on, a
  missing binary, a timeout, a non-zero exit or a core rejection raises
  ``ResolverBuildError`` naming the remedy. The Python helpers are not
  consulted as a rescue; flag-off display paths keep using them
  unchanged.
* **No extra configuration.** The binary is ``rust_resolver.cli_path``,
  bounded by ``rust_resolver.timeout_seconds``; policy stays in the
  resolved YAML the exporter ships in the narrow document.
* **No cache.** The narrow export is cheap and the header is not a hot
  loop; a derivation is recomputed on each call. There is no daemon and
  no scheduler warm job.
* **No selection search.** The narrow mode returns deload facts only;
  prescription stays on the full one-shot document.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any

from strength_coach.features import deload as deload_feature
from strength_coach.prescribe.resolver import ResolverBuildError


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
) -> DeloadPreview:
    """Derive the deload decision/preview for ``on_date`` in the core.

    Builds the narrow deload-only document (no session template or
    candidate pools; the derivation reads the date, raw
    schedule/ledger rows, symptom rows, relevance-bounded working
    sets and resolved policy) and runs the one-shot
    ``resolver-cli --deload-only`` process: no selection search runs
    and nothing is written. ``presentation`` is the adapter fact naming
    who asked (``features.deload.DELOAD_PRESENTATIONS``);
    standing-state surfaces use ``"issuance"`` without an issuance id,
    so a deferral in force is reported but not re-suggested.

    Every failure — missing binary, timeout, non-zero exit, exporter
    refusal, core rejection — raises ``ResolverBuildError``; there is
    no Python fallback. Callers reach here only with the Rust resolver
    enabled.
    """
    from strength_coach.prescribe import rust_export, rust_prescriber
    from strength_coach.prescribe.resolver_settings import ResolverSettings

    settings = ResolverSettings.load(conn, on_date)
    cli_path = str(settings.rust_cli_path or "").strip()
    if not cli_path:
        raise ResolverBuildError(
            "dispatch",
            "rust resolver is enabled but rust_resolver.cli_path is "
            "empty; set it in Settings -> Resolver -> Rust resolver "
            "or disable the Rust resolver there",
        )
    document = rust_export.build_deload_document(
        conn,
        for_date=on_date,
        context=deload_feature.DeloadContext(presentation=presentation),
    )
    derived = rust_prescriber.run_rust_deload_cli(
        cli_path, float(settings.rust_timeout_seconds), document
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

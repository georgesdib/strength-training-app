"""One-shot read-only deload adapter (#126).

Flag-on deload questions asked outside a build (the programme header,
the CLI prompt, the web/iOS confirmation gates and decision routes)
derive the decision/preview from the Rust core instead of the Python
helpers in ``features.deload``. ``deload_state`` and ``scheduled_event``
are the dispatching entries: core flag-on, Python helpers flag-off;
``local_state`` is the same for the regional rows the Today/Profile cards
and CLI ``deload status`` list. The exporter builds the narrow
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
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from strength_coach.features import deload as deload_feature
from strength_coach.features import injury_signal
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
    #: Core-only standing regional state (``regions``/``evaluation``), present even
    #: when another decision takes precedence. ``None`` flag-off; use ``local_state``.
    local_standing: Mapping[str, Any] | None = None

    @property
    def reactive(self) -> deload_feature.DeloadDecision | None:
        """The automatic decision in force; ``None`` under an accepted scheduled one."""
        if self.applied is None or self.applied.trigger == "scheduled":
            return None
        return self.applied


def deload_preview(
    conn: sqlite3.Connection,
    on_date: str,
    *,
    presentation: str = "issuance",
    issuance_id: str | None = None,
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
    so a deferral in force is reported but not re-suggested. A request
    gate passes its ``issuance_id`` so the core decides whether an
    earlier deferral asks again.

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
        context=deload_feature.DeloadContext(
            presentation=presentation, issuance_id=issuance_id,
        ),
    )
    derived = rust_prescriber.run_rust_deload_cli(
        cli_path, settings.rust_timeout_seconds, document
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
        local_standing=derived.get("local_standing"),
    )


def deload_state(
    conn: sqlite3.Connection,
    on_date: str,
    *,
    config: deload_feature.DeloadConfig,
    injury_config: injury_signal.InjuryConfig,
    presentation: str = "issuance",
    issuance_id: str | None = None,
) -> DeloadPreview:
    """Deload state for a question asked before a build, from one owner.

    Flag-on the core answers (``deload_preview``) with no Python fallback, so
    the question the athlete is asked and the build that follows come from the
    same derivation. Flag-off the Python helpers answer under the same
    presentation; ``config``/``injury_config`` are their resolved policy (the
    exporter resolves the same policy itself flag-on).
    """
    from strength_coach.prescribe.resolver_settings import ResolverSettings

    if ResolverSettings.load(conn, on_date).rust_enabled:
        return deload_preview(
            conn, on_date, presentation=presentation, issuance_id=issuance_id,
        )
    applied, suggestion, evaluation = deload_feature.compose_build_decision(
        conn, on_date,
        deload_feature.DeloadContext(
            presentation=presentation, issuance_id=issuance_id,
        ),
        config=config, injury_config=injury_config,
    )
    return DeloadPreview(
        applied=applied,
        suggestion=suggestion,
        scheduled=deload_feature.scheduled_decision(
            conn, on_date, config=config,
            include_deferred=presentation in ("issuance", "preview"),
        ),
        evaluation=evaluation,
    )


def local_state(
    conn: sqlite3.Connection,
    on_date: str,
    *,
    config: deload_feature.DeloadConfig,
    injury_config: injury_signal.InjuryConfig,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Regions whose local deload qualifies on a date, and the evaluation.

    Listed whether or not a spinal or accepted scheduled decision takes
    precedence: a region is still flaring either way. Flag-on from the core,
    fail-clear; flag-off from the Python helper.
    """
    from strength_coach.prescribe.resolver_settings import ResolverSettings

    if not ResolverSettings.load(conn, on_date).rust_enabled:
        diagnostics: dict[str, Any] = {}
        rows = deload_feature.local_deloads(
            conn, on_date, config=config, injury_config=injury_config,
            diagnostics=diagnostics,
        )
        return rows, diagnostics
    standing = deload_preview(conn, on_date).local_standing
    if standing is None:
        raise ResolverBuildError(
            "final_integrity",
            "rust resolver CLI returned no local deload state; rebuild it "
            "with cargo build --release in rust/ (tools/deploy_web.sh)",
        )
    return [dict(row) for row in standing["regions"]], dict(standing["evaluation"])


def scheduled_event(
    conn: sqlite3.Connection,
    on_date: str,
    *,
    config: deload_feature.DeloadConfig,
) -> deload_feature.DeloadDecision | None:
    """The due or deferred scheduled event an owner decision is recorded against.

    Flag-on from the core, fail-clear; flag-off from the Python helper. The
    ledger write itself stays with the caller.
    """
    from strength_coach.prescribe.resolver_settings import ResolverSettings

    if ResolverSettings.load(conn, on_date).rust_enabled:
        return deload_preview(conn, on_date).scheduled
    return deload_feature.scheduled_decision(
        conn, on_date, config=config, include_deferred=True
    )

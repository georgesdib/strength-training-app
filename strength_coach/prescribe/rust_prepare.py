"""Read-only access to the Rust resolver preparation pass.

The input document is assembled by the existing Rust exporter. The core
validates it and returns the prepared document, but does not run selection
or produce a prescription. Failures use the shared fail-closed CLI adapter;
there is deliberately no Python derivation fallback.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from strength_coach.prescribe.rust_prescriber import _run_rust_process


def prepare_document(
    cli_path: str,
    timeout_seconds: int,
    document: Mapping[str, Any],
) -> dict[str, Any]:
    """Return the core-prepared input document without running selection.

    The document must be the current versioned resolver input produced by
    rust_export.build_document. Unsupported schemas, invalid facts, process
    failures and malformed output propagate as ResolverBuildError through
    the shared fail-closed process adapter.
    """
    return _run_rust_process(cli_path, timeout_seconds, document, "--prepare-only")

"""Narrow Rust-backed read-only programme and injury context (issue #145)."""

from __future__ import annotations

from typing import Any

from strength_coach.prescribe import rust_export, rust_prescriber
from strength_coach.prescribe.resolver_settings import ResolverSettings


def read_only_context(conn: Any, on_date: str) -> dict[str, Any]:
    """Return core-derived programme and active-injury facts.

    This uses a dedicated bounded exporter and context-only CLI mode. It never
    builds a prescription document and deliberately has no Python fallback.
    """
    settings = ResolverSettings.load(conn, on_date)
    if not settings.rust_enabled:
        raise RuntimeError("read_only_context requires the Rust resolver flag")
    document = rust_export.build_read_only_context_document(conn, for_date=on_date)
    result = rust_prescriber.run_rust_context_cli(
        str(settings.rust_cli_path or ""),
        settings.rust_timeout_seconds,
        document,
    )
    if result.get("schema_version") != document.get("schema_version"):
        raise ValueError("Rust read-only context returned a mismatched schema version")
    window = result.get("competition_window")
    if window not in ("none", "peak", "taper"):
        raise ValueError("Rust read-only context returned an invalid competition window")
    regions = result.get("active_injury_regions")
    if not isinstance(regions, list):
        raise ValueError("Rust read-only context returned invalid active injury regions")
    return result

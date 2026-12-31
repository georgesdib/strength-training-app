"""Rust-owned read-only volume landmark and exposure facts (issue #145)."""

from __future__ import annotations

from typing import Any

from strength_coach.prescribe import rust_export, rust_prescriber
from strength_coach.prescribe.resolver_settings import ResolverSettings


def read_only_volume_facts(conn: Any, on_date: str, session_type: str) -> dict[str, Any]:
    """Return canonical Rust volume facts; never fall back when enabled."""
    settings = ResolverSettings.load(conn, on_date)
    if not settings.rust_enabled:
        raise RuntimeError("read_only_volume_facts requires the Rust resolver flag")
    document = rust_export.build_document(
        conn, for_date=on_date, session_type=session_type, seed=0
    )
    result = rust_prescriber.run_rust_volume_cli(
        settings.rust_cli_path, settings.rust_timeout_seconds, document
    )
    if result.get("schema_version") != document.get("schema_version"):
        raise ValueError("Rust read-only volume returned a mismatched schema version")
    if not isinstance(result.get("weekly_volume"), dict):
        raise ValueError("Rust read-only volume returned invalid weekly volume facts")
    if not isinstance(result.get("under_mev"), list):
        raise ValueError("Rust read-only volume returned invalid under-MEV facts")
    exposure = result.get("exposure")
    if not isinstance(exposure, dict):
        raise ValueError("Rust read-only volume returned invalid exposure facts")
    if not {"signal", "ratio", "abstain", "groups"} <= set(exposure):
        raise ValueError("Rust read-only volume returned incomplete exposure facts")
    if not {"groups", "band_low_total_sets", "band_high_total_sets"} <= set(result["weekly_volume"]):
        raise ValueError("Rust read-only volume returned incomplete weekly budget facts")
    return result

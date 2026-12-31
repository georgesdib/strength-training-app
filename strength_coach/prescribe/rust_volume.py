"""Rust-owned read-only volume landmark and exposure facts (issue #145)."""

from __future__ import annotations

from typing import Any

from strength_coach.prescribe import rust_export, rust_prescriber
from strength_coach.prescribe.resolver_settings import ResolverSettings


def _fail(message: str) -> ValueError:
    return ValueError(f"Rust read-only volume returned {message}")


def _validate_volume_output(result: Any, schema_version: Any) -> dict[str, Any]:
    """Check the narrow Rust volume output shape; malformed output fails closed."""
    if not isinstance(result, dict):
        raise _fail("a non-object document")
    if result.get("schema_version") != schema_version:
        raise _fail("a mismatched schema version")
    weekly = result.get("weekly_volume")
    if not isinstance(weekly, dict) or not {
        "groups", "band_low_total_sets", "band_high_total_sets"
    } <= set(weekly):
        raise _fail("incomplete weekly budget facts")
    if not isinstance(weekly["groups"], list):
        raise _fail("invalid weekly budget groups")
    for row in weekly["groups"]:
        if not isinstance(row, dict) or not {
            "group", "target_sets", "done_sets"
        } <= set(row):
            raise _fail("invalid weekly budget group row")
    under_mev = result.get("under_mev")
    if not isinstance(under_mev, list):
        raise _fail("invalid under-MEV facts")
    for row in under_mev:
        if not isinstance(row, dict) or not {
            "group", "mev", "average_sets", "weeks", "status", "blocked_region"
        } <= set(row):
            raise _fail("invalid under-MEV group row")
    exposure = result.get("exposure")
    if not isinstance(exposure, dict) or not {
        "acute_hard_sets", "chronic_hard_sets", "ratio", "signal", "abstain", "groups"
    } <= set(exposure):
        raise _fail("incomplete exposure facts")
    if exposure["signal"] not in {"high", "normal", "low", "unknown"}:
        raise _fail("an invalid exposure signal")
    if not isinstance(exposure["abstain"], list):
        raise _fail("invalid exposure abstentions")
    if not isinstance(exposure["groups"], list):
        raise _fail("invalid exposure groups")
    for row in exposure["groups"]:
        if not isinstance(row, dict) or not {
            "group", "acute_hard_sets", "chronic_hard_sets", "baseline", "ratio", "signal"
        } <= set(row):
            raise _fail("invalid exposure group row")
    return result


def read_only_volume_facts(
    conn: Any, on_date: str, session_type: str | None = None
) -> dict[str, Any]:
    """Return canonical Rust volume, under-MEV and exposure facts.

    The narrow exporter builds a dedicated read-only volume document (never a
    prescription document), the CLI runs the narrow mode, and malformed or
    mismatched output fails closed. There is no Python fallback while the Rust
    resolver flag is enabled. ``session_type`` is accepted for call-site
    compatibility; the read-only volume contract does not depend on it.
    """
    del session_type
    settings = ResolverSettings.load(conn, on_date)
    if not settings.rust_enabled:
        raise RuntimeError("read_only_volume_facts requires the Rust resolver flag")
    document = rust_export.build_read_only_volume_document(conn, for_date=on_date)
    result = rust_prescriber.run_rust_volume_cli(
        str(settings.rust_cli_path or ""),
        settings.rust_timeout_seconds,
        document,
    )
    schema_version = document.get("schema_version")
    if schema_version != rust_export.SCHEMA_VERSION:
        raise _fail("an invalid input schema version")
    return _validate_volume_output(result, schema_version)

"""Shared dispatch and fail-closed checks for narrow read-only Rust calls."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from strength_coach.prescribe import rust_export
from strength_coach.prescribe.resolver_settings import ResolverSettings

Runner = Callable[[str, int, Mapping[str, Any]], dict]


def run(
    conn: Any,
    on_date: str,
    *,
    name: str,
    build: Callable[..., dict[str, Any]],
    runner: Runner,
) -> dict[str, Any]:
    """Build the narrow document, run the CLI once and check the version.

    There is no Python fallback: a disabled flag is a caller error and any
    CLI or version failure raises.
    """
    settings = ResolverSettings.load(conn, on_date)
    if not settings.rust_enabled:
        raise RuntimeError(f"read-only {name} requires the Rust resolver flag")
    document = build(conn, for_date=on_date)
    result = runner(
        str(settings.rust_cli_path or ""), settings.rust_timeout_seconds, document
    )
    if not isinstance(result, dict) or (
        result.get("schema_version") != rust_export.SCHEMA_VERSION
    ):
        raise fail(name, "a mismatched schema version")
    return result


def fail(name: str, message: str) -> ValueError:
    return ValueError(f"Rust read-only {name} returned {message}")


def require(name: str, value: Any, fields: Mapping[str, Any]) -> dict[str, Any]:
    """Require an object whose `fields` exist with the stated JSON types."""
    if not isinstance(value, dict):
        raise fail(name, "a non-object")
    for key, kind in fields.items():
        if key not in value or not isinstance(value[key], kind):
            raise fail(name, f"an invalid {key!r}")
    return value

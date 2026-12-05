"""Structured model estimates: labelled, optional and never authoritative.

The model may compute a number, but only inside an `estimates` entry. The server fills the
provenance (model, generation time) and, for an allowlisted field, resolves the matching
authoritative value from the facts when it is unambiguous. No rule reads these entries.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable
from typing import Any

#: The only field names that may pair with an authoritative value.
ESTIMATE_FIELDS = ("e1rm_kg", "readiness.score", "load_kg")

#: Units used when the model omits one for an allowlisted field.
FIELD_UNITS = {"e1rm_kg": "kg", "load_kg": "kg", "readiness.score": None}

#: Bounds; the block is a summary, not a second report.
MAX_ESTIMATES = 8
MAX_LABEL = 120
MAX_BASIS = 240
MAX_UNIT = 16
MAX_LIMITATIONS = 3
MAX_LIMITATION = 240

_READINESS_KEYS = ("readiness_score", "score")
_FIELD_KEYS = {
    "e1rm_kg": ("e1rm_kg",),
    "load_kg": ("load_kg",),
    "readiness.score": _READINESS_KEYS,
}


def normalize(
    raw: Iterable[Any] | None,
    *,
    model: str | None,
    facts: Iterable[dict[str, Any]] | dict[str, Any] | None,
    generated_at: str | None = None,
) -> list[dict[str, Any]]:
    """Validate model estimates, add provenance and best-effort authoritative values."""
    if not isinstance(raw, list):
        return []
    payloads = _payloads(facts)
    stamp = generated_at or _now()
    out: list[dict[str, Any]] = []
    for item in raw[:MAX_ESTIMATES]:
        if not isinstance(item, dict):
            continue
        value = _number(item.get("value"))
        if value is None:
            continue
        field = _text(item.get("field"), 64) or ""
        if field not in ESTIMATE_FIELDS:
            field = ""
        label = _text(item.get("label"), MAX_LABEL) or field or "Model estimate"
        unit = _text(item.get("unit"), MAX_UNIT) or FIELD_UNITS.get(field) or ""
        entry: dict[str, Any] = {
            "field": field or None,
            "label": label,
            "value": value,
            "unit": unit or None,
            "basis": _text(item.get("basis"), MAX_BASIS) or None,
            "model": model or "model",
            "generated_at": stamp,
            "limitations": _limitations(item.get("limitations")),
        }
        if field:
            authoritative = _resolve(field, payloads)
            if authoritative is not None:
                entry["authoritative"] = authoritative
        out.append(entry)
    return out


def values(estimates: Iterable[dict[str, Any]]) -> tuple[float | int, ...]:
    """Numeric values, for the ungrounded-number warning."""
    return tuple(
        entry["value"] for entry in estimates if isinstance(entry.get("value"), (int, float))
    )


def _payloads(facts: Iterable[dict[str, Any]] | dict[str, Any] | None) -> list[dict[str, Any]]:
    if facts is None:
        return []
    if isinstance(facts, dict):
        return [facts]
    return [item for item in facts if isinstance(item, dict)]


def _resolve(field: str, payloads: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the unique authoritative value for a field, or None when ambiguous/absent."""
    found: list[float | int] = []
    for key in _FIELD_KEYS.get(field, ()):
        for payload in payloads:
            _collect(payload, key, found)
    unique: list[float | int] = []
    for value in found:
        if not any(float(value) == float(existing) for existing in unique):
            unique.append(value)
    if len(unique) != 1:
        return None
    return {"value": unique[0], "unit": FIELD_UNITS.get(field)}


def _collect(value: Any, key: str, out: list[float | int]) -> None:
    if isinstance(value, dict):
        for name, item in value.items():
            if name == key:
                number = _number(item)
                if number is not None:
                    out.append(number)
            else:
                _collect(item, key, out)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect(item, key, out)


def _number(value: Any) -> float | int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        text = value.strip().replace(",", ".")
        try:
            number = float(text)
        except ValueError:
            return None
        return int(number) if number.is_integer() else number
    return None


def _text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:limit]


def _limitations(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    out = []
    for item in value[:MAX_LIMITATIONS]:
        text = _text(item, MAX_LIMITATION)
        if text:
            out.append(text)
    return out


def _now() -> str:
    return (
        dt.datetime.now(dt.UTC)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )

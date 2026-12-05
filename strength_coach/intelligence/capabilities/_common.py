"""Shared envelope construction for the INT-2 capabilities.

Only boilerplate: the capability name/version, period, units, privacy, provenance and the
defaults for evidence/observations. No analytical logic lives here.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping, Sequence
from dataclasses import asdict, is_dataclass, replace
from typing import Any

from strength_coach.features.evidence import EvidenceItem, make_source_fingerprint
from strength_coach.intelligence.envelope import Envelope, FactBlock, Period, Privacy
from strength_coach.intelligence.service import ExecutionContext

UNITS = {"load": "kg", "velocity": "m/s", "duration": "min", "ratio": "ratio"}

TRAINING_PRIVACY = Privacy(
    classification="training",
    excluded_fields=("session notes", "symptom values", "body measurements", "free text"),
    redactions=(),
)

HEALTH_PRIVACY = Privacy(
    classification="health",
    excluded_fields=("session notes", "symptom narratives", "injury details", "free text"),
    redactions=("readiness values returned only for explicitly requested fields",),
)


def day_period(day: str, timezone: str) -> Period:
    return Period(start=day, end=day, days=1, weeks=None, timezone=timezone)


def window_period(start: str, end: str, days: int, weeks: int | None, timezone: str) -> Period:
    return Period(start=start, end=end, days=days, weeks=weeks, timezone=timezone)


def evidence_rows(value: Any) -> list[dict[str, Any]]:
    """Normalise an owner payload into the mapping rows a fingerprint can hash."""
    if value is None:
        return []
    if isinstance(value, Mapping):
        return [dict(value)]
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        rows: list[dict[str, Any]] = []
        for item in value:
            if isinstance(item, Mapping):
                rows.append(dict(item))
            elif is_dataclass(item) and not isinstance(item, type):
                rows.append(asdict(item))
            else:
                rows.append({"value": item})
        return rows
    return [{"value": value}]


def evidence_item(
    *,
    source: str,
    source_ids: Sequence[Any],
    start: str,
    end: str,
    value: Any,
    rows: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    n: int | None = None,
    unit: str | None = None,
    gate: str | None = None,
    comparability: str | None = None,
    quality_flags: Sequence[str] = (),
    limitations: Sequence[str] = (),
    rule_ids: Sequence[str] = (),
) -> dict[str, Any]:
    """Build one evidence item from an owner's own claim and source rows.

    The capability supplies no analytical value of its own: the value, count and rows are
    copied from the owning service's payload. Gate defaults follow the agreed policy: the
    owner's gate where it exists, otherwise signal above one observation and insufficient
    at zero.
    """
    count = n
    if count is None:
        count = len(list(source_ids)) or len(evidence_rows(rows))
    if gate is None:
        gate = "signal" if count > 0 else "insufficient"
    if comparability is None:
        comparability = "comparable" if count > 0 else "not_comparable"
    item = EvidenceItem(
        source=source,
        source_ids=tuple(str(identifier) for identifier in source_ids),
        window_start=start,
        window_end=end,
        value=value,
        source_fingerprint=make_source_fingerprint(evidence_rows(rows)),
        unit=unit,
        n=count,
        comparability=comparability,
        gate=gate,
        quality_flags=tuple(str(flag) for flag in quality_flags),
        limitations=tuple(str(text) for text in limitations),
        rule_ids=tuple(str(rule) for rule in rule_ids),
    )
    return item.as_dict()


def with_evidence(fact: FactBlock, items: Sequence[Mapping[str, Any]]) -> FactBlock:
    """Return the fact with the evidence ids declared, preserving any existing ones."""
    ids = list(fact.evidence_ids)
    for item in items:
        identifier = str(item.get("evidence_id"))
        if identifier not in ids:
            ids.append(identifier)
    return replace(fact, evidence_ids=tuple(ids))


def envelope(
    *,
    capability: str,
    version: str,
    status: str,
    as_of: str,
    period: Period,
    facts: Mapping[str, object],
    coverage: Mapping[str, int | float | str | None],
    execution: ExecutionContext,
    arguments: Mapping[str, object],
    modules: Sequence[str],
    missing: Sequence[str] = (),
    limitations: Sequence[str] = (),
    privacy: Privacy = TRAINING_PRIVACY,
    evidence: Sequence[Mapping[str, object]] = (),
    observations: Sequence[Mapping[str, object]] = (),
    quality_flags: Sequence[str] = (),
    units: Mapping[str, str] | None = None,
) -> Envelope:
    return Envelope(
        capability=capability,
        version=version,
        status=status,
        as_of=as_of,
        period=period,
        units=dict(UNITS) if units is None else dict(units),
        facts=facts,
        evidence=tuple(evidence),
        observations=tuple(observations),
        coverage=coverage,
        missing=tuple(missing),
        limitations=tuple(limitations),
        quality_flags=tuple(quality_flags),
        privacy=privacy,
        provenance=execution.provenance(
            capability=capability,
            version=version,
            arguments=arguments,
            modules=modules,
        ),
        generated_at=execution.generated_at,
    )


def parse_window(
    *,
    from_value: object,
    to_value: object,
    window_days: object,
    default_days: int,
    minimum_days: int,
    maximum_days: int,
    as_of: dt.date,
    require_from_to: bool = False,
) -> tuple[dt.date, dt.date]:
    """Resolve either explicit dates or a trailing window, with one validation rule."""
    from strength_coach.intelligence.errors import IntelligenceError
    from strength_coach.intelligence.registry import require_date, require_int

    has_from = from_value is not None
    has_to = to_value is not None
    has_window = window_days is not None
    if has_from != has_to:
        raise IntelligenceError(
            "invalid_argument", "from and to must be provided together", field="from"
        )
    if has_from and has_window:
        raise IntelligenceError(
            "invalid_argument", "provide either from/to or window_days, not both", field="window_days"
        )
    if not has_from and not has_window and require_from_to:
        raise IntelligenceError(
            "invalid_argument", "from and to are required", field="from"
        )
    if has_from:
        start = require_date(from_value, "from")
        end = require_date(to_value, "to")
        if start > end:
            raise IntelligenceError(
                "invalid_argument", "from must not be after to", field="from"
            )
        span = (end - start).days + 1
        if span > maximum_days:
            raise IntelligenceError(
                "invalid_argument", f"date range must be at most {maximum_days} days",
                field="from",
            )
        return start, end
    days = require_int(
        default_days if window_days is None else window_days,
        "window_days",
        minimum=minimum_days,
        maximum=maximum_days,
    )
    end = as_of
    return end - dt.timedelta(days=days - 1), end

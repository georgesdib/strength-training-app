"""Global readiness score, with a manual override.

This is the shadow-first implementation of docs/READINESS-SCORE.md:

* subjective fields drive the score (sleep, energy, mood, stress, soreness);
* HRV and RHR enter only with a 28-day baseline and half the weight of a subjective field;
* an optional device-computed wearable score is a 10% blend, never a replacement;
* legacy squat/bench/deadlift readiness are labels, never inputs;
* grip is capacity, never a daily score input;
* a score needs at least three core fields and sleep or energy;
* one manual override per day wins over the computed score;
* an explicit override is still used when no numeric score can be formed, while the status
  stays insufficient/unknown;
* the injury signal is a ceiling, not an average.

The load factor is deliberately small and explicit. Nothing here writes a prescription.
"""

from __future__ import annotations

import datetime as dt
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from strength_coach.features import injury_signal, readiness_registry
from strength_coach.features import readiness as readiness_config
from strength_coach.store import queries
from strength_coach.utils import readiness as readiness_utils

CORE_FIELDS = readiness_utils.CORE_SCORE_FIELDS
MIN_CORE_FIELDS = 3
FACTOR_BANDS = ((0.80, 1.00, 0), (0.60, 0.95, 1), (0.40, 0.90, 1), (0.00, 0.85, 2))


@dataclass(frozen=True)
class Component:
    """One readiness-score component with its value, weight, and source."""

    field: str
    value: float
    normalised: float
    weight: float


@dataclass(frozen=True)
class ReadinessAssessment:
    """Composite readiness score, component evidence, and interpretation metadata."""

    on_date: str
    status: str                 # ready | insufficient | unknown
    score: float | None
    components: tuple[Component, ...]
    basis: str
    override: Mapping[str, dict] | None
    context_flags: tuple[str, ...] = ()
    device_suppressed: bool = False

    def as_dict(self) -> dict:
        return {
            "on_date": self.on_date,
            "status": self.status,
            "score": self.score,
            "basis": self.basis,
            "components": [
                {"field": c.field, "value": c.value, "normalised": c.normalised,
                 "weight": c.weight}
                for c in self.components
            ],
            "context_flags": list(self.context_flags),
            "device_suppressed": self.device_suppressed,
        }


def factor_for(score: float | None) -> tuple[float, int]:
    if score is None:
        return 1.0, 0
    for low, factor, rir in FACTOR_BANDS:
        if score >= low:
            return factor, rir
    return 0.85, 2


def _core_values(
    readiness: Mapping[str, Any] | None, registry: readiness_registry.Registry
) -> list[Component]:
    """Enabled core metrics, normalised by the top of their declared scale.

    The seed scale is 1-5, where value / scale_max reproduces the pre-registry mapping
    (1 -> 0.2, 5 -> 1.0); a lower-is-better metric is inverted. A value outside the declared
    scale is treated as absent, matching the old 1-5 check.
    """
    if not readiness:
        return []
    out = []
    for metric in registry.core:
        if not metric.enabled:
            continue
        value = readiness.get(metric.key)
        if value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        low = 1.0 if metric.scale_min is None else float(metric.scale_min)
        high = metric.scale_max
        if high is None or float(high) <= 0 or not low <= number <= float(high):
            continue
        normalised = number / float(high)
        if not metric.higher_is_better:
            normalised = 1.0 - normalised
        out.append(Component(metric.key, number, _clamp(normalised), metric.weight))
    return out


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, value))


_DEVICE_LABELS = {"hrv_ms": "HRV", "rhr_bpm": "RHR"}


def _device_components(conn, data: Mapping[str, Any], on_date: str,
                       config: readiness_config.ReadinessConfig,
                       context_flags: tuple[str, ...],
                       registry: readiness_registry.Registry,
                       *,
                       baseline_rows: Mapping[str, Mapping[str, Any]] | None = None):
    """Baseline-relative device components, with an explicit missing-baseline note."""
    if any(flag in config.device_suppression_flags for flag in context_flags):
        return [], ["HRV/RHR suppressed by readiness context flag"]
    components: list[Component] = []
    notes: list[str] = []
    for metric in registry.device:
        if not metric.enabled:
            continue
        field = metric.key
        try:
            value = float(data.get(field))
        except (TypeError, ValueError):
            continue
        if baseline_rows is None:
            history = queries.readiness_history(conn, on_date, metric.baseline_days)
        else:
            boundary = dt.date.fromisoformat(str(on_date))
            start = (boundary - dt.timedelta(days=int(metric.baseline_days))).isoformat()
            end = (boundary - dt.timedelta(days=1)).isoformat()
            history = [
                baseline_rows[day]
                for day in sorted(baseline_rows)
                if start <= day <= end
            ]
        values = []
        for row in history:
            try:
                number = float(row.get(field))
            except (TypeError, ValueError):
                continue
            if number > 0:
                values.append(number)
        minimum = int(metric.min_readings or 1)
        label = _DEVICE_LABELS.get(field, metric.label)
        if len(values) < minimum:
            notes.append(f"{label} present, baseline {len(values)}/{minimum} readings")
            continue
        baseline = statistics.median(values)
        ratio = value / baseline
        # 0.5 is baseline; a 50% deviation maps to 0 or 1. The slope is a heuristic, not a
        # validated clinical cutoff; its low weight is what keeps that honest.
        slope = float(metric.slope or 0.5)
        delta = ratio - 1.0 if metric.higher_is_better else 1.0 - ratio
        normalised = 0.5 + delta / (2.0 * slope)
        components.append(Component(field, value, _clamp(normalised), metric.weight))
    return components, notes


def _wearable(data: Mapping[str, Any], weight: float):
    value = data.get("wearable_score")
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not 0 <= number <= 100:
        return None
    return Component("wearable_score", number, number / 100.0, weight)


def _basis(components: tuple[Component, ...], notes: list[str],
           registry: readiness_registry.Registry) -> str:
    parts: list[str] = []
    core_weights = {metric.weight for metric in registry.core if metric.enabled}
    if core_weights == {1.0}:
        parts.append("weighted subjective core (1.0 each)")
    else:
        weights = ", ".join(f"{weight:g}" for weight in sorted(core_weights))
        parts.append(f"weighted subjective core ({weights})")
    device_keys = {metric.key for metric in registry.device}
    if any(component.field in device_keys for component in components):
        device_weights = {metric.weight for metric in registry.device if metric.enabled}
        if device_weights == {0.5}:
            parts.append("HRV/RHR baseline-relative (0.5 each)")
        else:
            weights = ", ".join(f"{weight:g}" for weight in sorted(device_weights))
            parts.append(f"HRV/RHR baseline-relative ({weights})")
    parts.extend(notes)
    if any(component.field == "wearable_score" for component in components):
        parts.append(f"optional wearable blended at {registry.wearable_weight:.0%}")
    return "; ".join(parts)


def _partial_basis(reason: str, override: Mapping[str, dict] | None) -> str:
    """Say that an override is the only readiness statement when no score can be formed."""
    if not override:
        return reason
    return f"{reason}; manual readiness override (no numeric score)"


class ReadinessRequired(ValueError):
    """A current/future prescription date lacks a usable readiness score."""


def parse_date(value: str, *, field: str = "date") -> str:
    """Validate and normalise one ISO date at the shared CLI/web boundary."""
    try:
        return dt.date.fromisoformat(str(value)).isoformat()
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be an ISO date (YYYY-MM-DD)") from exc


def require_ready(
    conn,
    on_date: str,
    *,
    allow_unknown: bool = False,
    current_only: bool = True,
) -> ReadinessAssessment:
    """Apply the canonical readiness gate without inventing a second interpretation.

    Historical dates remain reproducible. A current/future date needs a formed score unless the
    caller explicitly acknowledges an unknown/partial score.
    """
    day = parse_date(on_date)
    if current_only and day < dt.date.today().isoformat():
        return compute(conn, day)
    assessment = compute(conn, day)
    if assessment.status != "ready" and not allow_unknown:
        raise ReadinessRequired(
            f"readiness required for {day}: {assessment.status} — "
            f"{assessment.basis}; acknowledge an unknown/partial score to proceed"
        )
    return assessment


def compute(conn, on_date: str, config: readiness_config.ReadinessConfig | None = None, *,
            baseline_rows: Mapping[str, Mapping[str, Any]] | None = None,
            registry: readiness_registry.Registry | None = None,
            definitions: dict[str, dict] | None = None,
            day_rows: Mapping[str, Mapping[str, Any]] | None = None,
            field_names: set[str] | None = None,
            contexts: Mapping[str, Sequence[str]] | None = None,
            overrides: Mapping[str, Mapping[str, Any]] | None = None,
            ) -> ReadinessAssessment:
    """Score one day from the canonical readiness inputs.

    baseline_rows and registry are optional prefetches used by compute_series; when omitted the
    function reads them itself, so every existing caller is unchanged.
    """
    config = config or readiness_config.ReadinessConfig.load()
    if registry is None:
        registry = readiness_registry.load(conn, on_date, definitions=definitions)
    if registry is None:
        raise RuntimeError("readiness registry is missing; run the migrations")
    if day_rows is None:
        data = queries.readiness_day(conn, on_date)
    else:
        merged = day_rows.get(str(on_date))
        names = field_names or set()
        data = (
            dict(merged)
            if merged is not None and any(merged.get(field) is not None for field in names)
            else None
        )
    context_flags = (
        tuple(contexts.get(str(on_date), ()))
        if contexts is not None
        else tuple(queries.readiness_context(conn, on_date))
    )
    components = _core_values(data, registry)
    override = (
        dict(overrides[str(on_date)])
        if overrides is not None and str(on_date) in overrides
        else (None if overrides is not None else queries.readiness_override(conn, on_date))
    )
    present = {c.field for c in components}
    # min_core_fields counts only the metrics the registry declares as counting core fields:
    # a metric with counts_as_core = false may still contribute to the score, but it cannot
    # satisfy the minimum required-field gate. The registry parser validates min_core_fields
    # against the same set, so the gate and the validation cannot disagree.
    core_by_key = {metric.key: metric for metric in registry.core if metric.enabled}
    counting_fields = {
        component.field
        for component in components
        if core_by_key.get(component.field) is not None
        and core_by_key[component.field].counts_as_core
    }
    # A day without a numeric score still honours an explicit override (READINESS-SCORE §2.2a):
    # the athlete's dated statement is not a fabrication, and the status says no score formed.
    if data is None:
        return ReadinessAssessment(
            on_date, "unknown", None, (), _partial_basis("no readiness entry", override),
            override, context_flags=context_flags,
        )
    required = list(registry.require_any_of)
    required_text = (
        required[0] if len(required) == 1
        else ", ".join(required[:-1]) + " or " + required[-1]
    )
    if len(counting_fields) < registry.min_core_fields or not (set(required) & present):
        return ReadinessAssessment(
            on_date, "insufficient", None, tuple(components),
            _partial_basis(
                f"{len(counting_fields)} core field(s); need {registry.min_core_fields} "
                f"and {required_text}",
                override,
            ),
            override, context_flags=context_flags,
        )

    device_components, device_notes = _device_components(
        conn, data, on_date, config, context_flags, registry, baseline_rows=baseline_rows
    )
    suppressed = any(flag in config.device_suppression_flags for flag in context_flags)
    components.extend(device_components)
    wearable = _wearable(data, registry.wearable_weight)
    if wearable is not None:
        components.append(wearable)

    total_weight = sum(c.weight for c in components if c.field not in {"wearable_score"})
    score = sum(c.normalised * c.weight for c in components
                if c.field not in {"wearable_score"}) / total_weight
    if wearable is not None:
        score = (score * (1.0 - registry.wearable_weight)
                 + wearable.normalised * registry.wearable_weight)
    score = _clamp(score)

    if override is not None:
        score = float(override["value"])

    return ReadinessAssessment(
        on_date=on_date,
        status="ready",
        score=score,
        components=tuple(components),
        basis=_basis(components, device_notes, registry),
        override=override,
        context_flags=context_flags,
        device_suppressed=suppressed,
    )


def compute_series(
    conn,
    days: Sequence[str],
    config: readiness_config.ReadinessConfig | None = None,
) -> list[ReadinessAssessment]:
    """Score several days with one merged baseline read.

    The canonical merge is per-day independent, so slicing a wider prefetch yields exactly the
    rows each day's baseline window needs; the result is bit-exact with calling compute per day.
    The registry is loaded once per day but reused by that day's computation.
    """
    ordered = [str(day) for day in days]
    if not ordered:
        return []
    config = config or readiness_config.ReadinessConfig.load()
    definitions = queries.metric_definitions(conn)
    first, last = min(ordered), max(ordered)
    field_names = queries.readiness_field_names(conn, last)
    day_rows = queries.readiness_rows(conn, first, last)
    contexts = queries.readiness_contexts(conn, first, last)
    overrides = queries.readiness_overrides(conn, first, last)
    registry_rows = queries.readiness_registry_rows(conn, last)
    registries: dict[str, readiness_registry.Registry] = {}
    parsed_by_id: dict[int, readiness_registry.Registry] = {}
    max_baseline = 0
    for day in ordered:
        effective = next(
            (row for row in reversed(registry_rows) if str(row["effective_from"]) <= day),
            None,
        )
        if effective is None:
            raise RuntimeError("readiness registry is missing; run the migrations")
        registry_id = int(effective["registry_id"])
        registry = parsed_by_id.get(registry_id)
        if registry is None:
            registry = readiness_registry.load_row(
                conn, effective, definitions=definitions
            )
            parsed_by_id[registry_id] = registry
        registries[day] = registry
        for metric in registry.device:
            if metric.enabled:
                max_baseline = max(max_baseline, int(metric.baseline_days or 0))
    baseline_rows: Mapping[str, Mapping[str, Any]] = {}
    if max_baseline:
        start = (
            dt.date.fromisoformat(min(ordered)) - dt.timedelta(days=max_baseline)
        ).isoformat()
        end = (dt.date.fromisoformat(max(ordered)) - dt.timedelta(days=1)).isoformat()
        baseline_rows = queries.readiness_rows(conn, start, end)
    return [
        compute(
            conn, day, config,
            baseline_rows=baseline_rows,
            registry=registries[day],
            definitions=definitions,
            day_rows=day_rows,
            field_names=field_names,
            contexts=contexts,
            overrides=overrides,
        )
        for day in ordered
    ]


def _ceiling(status: str, weight: int) -> float:
    """Load ceiling for one region's status; only an active flare reduces load.

    `monitoring` used to cap at 80/85%, which meant a clean reading lowered every linked lift
    for up to 28 days: honest logging was punished, and a region with no flare history was
    treated as though it were recovering from one. Monitoring is advisory now (amendment to
    DEC-INJURY-04): the cap tracks whether a flare is still being reported, never how long ago
    the last one was.
    """
    if status == injury_signal.STATUS_ACTIVE:
        return 0.50 if weight >= injury_signal.WEIGHT_DIRECT else 0.60
    return 1.0


def injury_ceiling(conn, on_date: str, exercise_id: str,
                   entity: Mapping[str, Any] | None = None,
                   *, signal: injury_signal.InjurySignal | None = None,
                   config: injury_signal.InjuryConfig | None = None) -> float:
    """Lowest ceiling among regions that load this exercise; 1.0 when none apply.

    The low back is excluded because `MOD-BACK-001` owns that flare: it holds effort and
    caps the erector dose. Counting the region here as well applied the back response twice
    (a readiness RIR bump on top of the flare's hold) and could push the RIR above the
    flare's documented 3 (DEC-INJURY-04). This mirrors `_injury_warnings`, which also
    skips the low back so the modifier's own warning is not duplicated.
    """
    cfg = config or injury_signal.InjuryConfig.load()
    sig = signal or injury_signal.compute(conn, on_date)
    props = entity or {}
    ceiling = 1.0
    for rule in cfg.regions.values():
        if rule.region == "low_back":
            continue
        weight = rule.weight(exercise_id, props)
        if not weight:
            continue
        region = sig.region(rule.region)
        if region is None:
            continue
        ceiling = min(ceiling, _ceiling(region.status, weight))
    return ceiling


def effective(assessment: ReadinessAssessment, conn, exercise_id: str,
              entity: Mapping[str, Any] | None = None,
              *, signal: injury_signal.InjurySignal | None = None,
              config: injury_signal.InjuryConfig | None = None):
    """Return (score, factor, rir_bump, ceiling) for one exercise."""
    base = assessment.score
    if base is None and assessment.override is not None:
        base = float(assessment.override["value"])
    ceiling = injury_ceiling(conn, assessment.on_date, exercise_id, entity,
                             signal=signal, config=config)
    score = min(base if base is not None else 1.0, ceiling)
    factor, rir = factor_for(score)
    return score, factor, rir, ceiling

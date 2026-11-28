"""Global and per-category readiness scores, with manual overrides.

This is the shadow-first implementation of docs/READINESS-SCORE.md:

* subjective fields drive the score (sleep, energy, mood, stress, soreness);
* HRV and RHR enter only with a 28-day baseline and half the weight of a subjective field;
* an optional device-computed wearable score is a 10% blend, never a replacement;
* legacy squat/bench/deadlift readiness are labels, never inputs;
* grip is capacity, never a daily score input;
* a score needs at least three core fields and sleep or energy;
* category overrides win over global overrides, which win over the computed score;
* an explicit override is still used when no numeric score can be formed, while the status
  stays insufficient/unknown;
* the injury signal is a ceiling, not an average.

The load factor is deliberately small and explicit. Nothing here writes a prescription.
"""

from __future__ import annotations

import datetime as dt
import statistics
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from strength_coach.features import injury_signal, readiness_registry
from strength_coach.features import readiness as readiness_config
from strength_coach.store import queries
from strength_coach.utils import readiness as readiness_utils

CORE_FIELDS = readiness_utils.CORE_SCORE_FIELDS
MIN_CORE_FIELDS = 3
FACTOR_BANDS = ((0.80, 1.00, 0), (0.60, 0.95, 1), (0.40, 0.90, 1), (0.00, 0.85, 2))

# Movement/muscle categories. The category is the training unit; the region is evidence.
# The vocabulary lives in utils because the store validates override scopes with it and may
# not import features (layering); re-exported here so the score keeps one public name.
CATEGORY_PATTERNS: Mapping[str, tuple[str, ...]] = readiness_utils.CATEGORY_PATTERNS
PATTERN_TO_CATEGORY = readiness_utils.PATTERN_TO_CATEGORY


@dataclass(frozen=True)
class Component:
    field: str
    value: float
    normalised: float
    weight: float


@dataclass(frozen=True)
class ReadinessAssessment:
    on_date: str
    status: str                 # ready | insufficient | unknown
    score: float | None
    components: tuple[Component, ...]
    basis: str
    overrides: Mapping[str, dict]
    category_scores: Mapping[str, float]
    category_factors: Mapping[str, tuple[float, int]]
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
            "overrides": {k: dict(v) for k, v in self.overrides.items()},
            "category_scores": dict(self.category_scores),
            "category_factors": {k: {"factor": v[0], "rir_bump": v[1]}
                                 for k, v in self.category_factors.items()},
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


def category_for(exercise_id: str, entity: Mapping[str, Any] | None = None) -> str | None:
    props = entity or {}
    pattern = props.get("pattern")
    if pattern:
        pattern = str(pattern)
        if pattern.startswith("pattern:"):
            pattern = pattern.split(":", 1)[1]
        return PATTERN_TO_CATEGORY.get(pattern)
    return None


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
                       registry: readiness_registry.Registry):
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
        history = queries.readiness_history(conn, on_date, metric.baseline_days)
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


def _partial_basis(reason: str, overrides: Mapping[str, dict]) -> str:
    """Say that an override is the only readiness statement when no score can be formed."""
    if not overrides:
        return reason
    return f"{reason}; manual readiness override (no numeric score)"


def _override_categories(
    overrides: Mapping[str, dict],
) -> tuple[dict[str, float], dict[str, tuple[float, int]]]:
    """Category values for a day that cannot form a numeric score.

    Only an explicit override can produce a value here, so the assessment status stays
    `insufficient` or `unknown`: the override is a dated athlete statement, not a computed
    score. Category wins over global, exactly as it does when a score exists.
    """
    scores: dict[str, float] = {}
    factors: dict[str, tuple[float, int]] = {}
    global_override = overrides.get("global")
    for category in CATEGORY_PATTERNS:
        row = overrides.get(f"category:{category}") or global_override
        if row is None:
            continue
        value = float(row["value"])
        scores[category] = value
        factors[category] = factor_for(value)
    return scores, factors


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


def compute(conn, on_date: str, config: readiness_config.ReadinessConfig | None = None) -> ReadinessAssessment:
    config = config or readiness_config.ReadinessConfig.load()
    registry = readiness_registry.load(conn, on_date)
    if registry is None:
        raise RuntimeError("readiness registry is missing; run the migrations")
    data = queries.readiness_day(conn, on_date)
    context_flags = tuple(queries.readiness_context(conn, on_date))
    components = _core_values(data, registry)
    overrides = queries.readiness_overrides(conn, on_date)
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
    override_scores, override_factors = _override_categories(overrides)
    if data is None:
        return ReadinessAssessment(
            on_date, "unknown", None, (), _partial_basis("no readiness entry", overrides),
            overrides, override_scores, override_factors,
            context_flags=context_flags,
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
                overrides,
            ),
            overrides, override_scores, override_factors, context_flags=context_flags,
        )

    device_components, device_notes = _device_components(
        conn, data, on_date, config, context_flags, registry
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

    global_override = overrides.get("global")
    if global_override is not None:
        score = float(global_override["value"])

    categories: dict[str, float] = {}
    factors: dict[str, tuple[float, int]] = {}
    for category in CATEGORY_PATTERNS:
        value = score
        override = overrides.get(f"category:{category}")
        if override is not None:
            value = float(override["value"])
        categories[category] = value
        factors[category] = factor_for(value)

    return ReadinessAssessment(
        on_date=on_date,
        status="ready",
        score=score,
        components=tuple(components),
        basis=_basis(components, device_notes, registry),
        overrides=overrides,
        category_scores=categories,
        category_factors=factors,
        context_flags=context_flags,
        device_suppressed=suppressed,
    )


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
    category = category_for(exercise_id, entity)
    base = assessment.score if category is None else assessment.category_scores.get(
        category, assessment.score
    )
    if base is None:
        # No computed score today: only an explicit global override can supply a base, so an
        # unclassified exercise is not left without the athlete's own statement.
        global_override = assessment.overrides.get("global")
        if global_override is not None:
            base = float(global_override["value"])
    ceiling = injury_ceiling(conn, assessment.on_date, exercise_id, entity,
                             signal=signal, config=config)
    score = min(base if base is not None else 1.0, ceiling)
    factor, rir = factor_for(score)
    return score, factor, rir, ceiling

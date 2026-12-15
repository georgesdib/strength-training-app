"""Load ceilings and the one-step factor ladder used by the prescription engine.

These survived the readiness removal because they are not preparedness signals: the ceiling is
injury-derived, and the ladder exists so a per-lift performance adjustment can take one step down
and never up. Keeping them out of the deleted score module lets the prescription path stay
readable.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from strength_coach.features import injury_signal

#: (minimum score, factor, RIR bump). The ladder is downward-only.
FACTOR_BANDS = ((0.80, 1.00, 0), (0.60, 0.95, 1), (0.40, 0.90, 1), (0.00, 0.85, 2))
_STEP_LADDER = ((1.00, 0), (0.95, 1), (0.90, 1), (0.85, 2))


def step_down(factor: float, rir_bump: int) -> tuple[float, int]:
    """One step down the factor ladder, never further and never up.

    The per-lift adjustment may take one step only: it is an unvalidated prior, so it must
    not stack bands. The RIR bump never decreases.
    """
    for index, (band, _band_rir) in enumerate(_STEP_LADDER):
        if abs(band - float(factor)) < 1e-9:
            if index + 1 < len(_STEP_LADDER):
                lower, lower_rir = _STEP_LADDER[index + 1]
                return lower, max(int(rir_bump), lower_rir)
            return band, int(rir_bump)
    for band, band_rir in _STEP_LADDER:
        if band < float(factor) - 1e-9:
            return band, max(int(rir_bump), band_rir)
    return float(factor), int(rir_bump)


def factor_for(score: float | None) -> tuple[float, int]:
    """The factor and RIR bump for a score band; None leaves the load untouched."""
    if score is None:
        return 1.0, 0
    for low, factor, rir in FACTOR_BANDS:
        if score >= low:
            return factor, rir
    return 0.85, 2


def _ceiling(status: str, weight: int) -> float:
    """Load ceiling for one region's status; only an active flare reduces load.

    Monitoring used to cap at 80/85%, which meant a clean reading lowered every linked lift
    for up to 28 days: honest logging was punished, and a region with no flare history was
    treated as though it were recovering from one. Monitoring is advisory now (amendment to
    DEC-INJURY-04): the cap tracks whether a flare is still being reported, never how long ago
    the last one was.
    """
    if status == injury_signal.STATUS_ACTIVE:
        return 0.50 if weight >= injury_signal.WEIGHT_DIRECT else 0.60
    return 1.0


def injury_ceiling(
    conn,
    on_date: str,
    exercise_id: str,
    entity: Mapping[str, Any] | None = None,
    *,
    signal: injury_signal.InjurySignal | None = None,
    config: injury_signal.InjuryConfig | None = None,
) -> float:
    """Lowest ceiling among regions that load this exercise; 1.0 when none apply.

    The low back is excluded because MOD-BACK-001 owns that flare: it holds effort and caps
    the erector dose. Counting the region here as well applied the back response twice (a
    readiness RIR bump on top of the flare's hold) and could push the RIR above the flare's
    documented 3 (DEC-INJURY-04). This mirrors _injury_warnings, which also skips the low
    back so the modifier's own warning is not duplicated.
    """
    cfg = config if config is not None else injury_signal.InjuryConfig.load()
    sig = signal or injury_signal.compute(conn, on_date)
    return _ceiling_from_signal(cfg, sig, exercise_id, entity or {})


def injury_ceiling_from_store(
    store,
    on_date: str,
    exercise_id: str,
    entity: Mapping[str, Any] | None = None,
    *,
    signal: injury_signal.InjurySignal | None = None,
    config: injury_signal.InjuryConfig | None = None,
) -> float:
    """`injury_ceiling`, reading the injury signal through the store view."""
    return injury_ceiling_from_signal(
        exercise_id, entity, signal=signal or store.injury_signal(), config=config,
    )


def injury_ceiling_from_signal(
    exercise_id: str,
    entity: Mapping[str, Any] | None = None,
    *,
    signal: injury_signal.InjurySignal,
    config: injury_signal.InjuryConfig | None = None,
) -> float:
    """`injury_ceiling`, from a signal the caller already resolved.

    This is the core-boundary entry point: the build carries the signal in its input document,
    so it needs the ceiling arithmetic without a read.
    """
    cfg = config if config is not None else injury_signal.InjuryConfig.load()
    return _ceiling_from_signal(cfg, signal, exercise_id, entity or {})


def _ceiling_from_signal(
    cfg, sig, exercise_id: str, props: Mapping[str, Any],
) -> float:
    """The shared ceiling arithmetic, from one resolved injury signal."""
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

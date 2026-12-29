"""Load ceilings and the one-step factor ladder used by the prescription engine.

These survived the readiness removal because they are not preparedness signals: the ceiling is
injury-derived, and the ladder exists so a per-lift performance adjustment can take one step down
and never up. Keeping them out of the deleted score module lets the prescription path stay
readable.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from strength_coach.domain.load_adjustment import LoadAdjustmentConfig
from strength_coach.features import injury_signal


def step_down(
    factor: float, rir_bump: int, config: LoadAdjustmentConfig
) -> tuple[float, int]:
    """One step down the YAML factor ladder, never further and never up.

    The per-lift adjustment may take one step only: it is an unvalidated prior, so it must
    not stack bands. The RIR bump never decreases. Bands are YAML
    (`thresholds.v1.yaml` `load_adjustment.factor_bands`, issue #96 PR A);
    no ladder is compiled in here.
    """
    ladder = [(band.factor, band.rir_bump) for band in config.factor_bands]
    for index, (band, _band_rir) in enumerate(ladder):
        if abs(band - float(factor)) < 1e-9:
            if index + 1 < len(ladder):
                lower, lower_rir = ladder[index + 1]
                return lower, max(int(rir_bump), lower_rir)
            return band, int(rir_bump)
    for band, band_rir in ladder:
        if band < float(factor) - 1e-9:
            return band, max(int(rir_bump), band_rir)
    return float(factor), int(rir_bump)


def factor_for(
    score: float | None, config: LoadAdjustmentConfig
) -> tuple[float, int]:
    """The factor and RIR bump for a score band; None leaves the load untouched."""
    if score is None:
        return 1.0, 0
    for band in config.factor_bands:
        if score >= band.min_score:
            return band.factor, band.rir_bump
    last = config.factor_bands[-1]
    return last.factor, last.rir_bump


def _ceiling(cfg: injury_signal.InjuryConfig, status: str, weight: int) -> float:
    """Load ceiling for one region's status; only an active flare reduces load.

    Monitoring used to cap at 80/85%, which meant a clean reading lowered every linked lift
    for up to 28 days: honest logging was punished, and a region with no flare history was
    treated as though it were recovering from one. Monitoring is advisory now (amendment to
    DEC-INJURY-04): the cap tracks whether a flare is still being reported, never how long ago
    the last one was.
    """
    if status == injury_signal.STATUS_ACTIVE:
        # Values are YAML (`injuries.v1.yaml` `load_ceiling`), supplied
        # through the injury config; no ceiling is compiled in here.
        ceiling = (
            cfg.ceiling_direct
            if weight >= injury_signal.WEIGHT_DIRECT
            else cfg.ceiling_indirect
        )
        if ceiling is None:
            raise injury_signal.InjuryConfigError(
                "injuries config missing required key: load_ceiling"
            )
        return ceiling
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

    The region carrying `policy.back_flare` is excluded because MOD-BACK-001 owns that
    response: it holds effort and caps the erector dose. Counting the region here as well
    applied the back response twice (a readiness RIR bump on top of the flare's hold) and
    could push the RIR above the flare's documented 3 (DEC-INJURY-04). This mirrors
    _injury_warnings, which also skips the low back so the modifier's own warning is not
    duplicated.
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
    back_region = cfg.back_flare_region
    for rule in cfg.regions.values():
        if rule.region == back_region:
            continue
        weight = rule.weight(exercise_id, props)
        if not weight:
            continue
        region = sig.region(rule.region)
        if region is None:
            continue
        ceiling = min(ceiling, _ceiling(cfg, region.status, weight))
    return ceiling

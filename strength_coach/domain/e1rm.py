"""Estimated one-rep-max arithmetic.

Two estimates are provided and they answer different questions:

* `epley` — the standard formula, used on sets with no usable RIR.
* `epley_rir_adjusted` — the same formula with RIR folded into the rep count, i.e.
  "reps left in the tank" are treated as reps that were not performed.

The second is an APPROXIMATION, not a validated equation (ASSUMPTION-03). It is
therefore always tagged with its method name so an e1RM series can be recomputed under
a different convention without silently mixing methods.

Why a rep cap: Epley and Brzycki are accurate at low rep counts and degrade as reps rise
(the comparisons in sportRxiv report ~3-4 kg error for Epley/Brzycki at low reps). Beyond
`MAX_RELIABLE_REPS` an estimate is still returned but marked `degraded`, and beyond
`MAX_USABLE_REPS` it is rejected outright — a 30-rep set is not a strength measurement,
and the log contains a 1015-rep typo.
"""

from __future__ import annotations

from dataclasses import dataclass

from strength_coach.utils import config_io


def _rep_caps() -> tuple[int, int]:
    """The YAML rep caps, fail-fast: no code default may invent them.

    `config/thresholds.v1.yaml` (`load.e1rm_max_reliable_reps` /
    `load.e1rm_max_usable_reps`) is the single source: this module,
    the settings UI and the Rust core's `history.e1rm_policy` all
    resolve from it (a profile override reaches both prescription
    paths through `Thresholds`).
    """
    raw, _source = config_io.load_yaml("thresholds")
    load = raw.get("load") if isinstance(raw, dict) else None
    if not isinstance(load, dict):
        raise ValueError("thresholds config missing required key: load")
    caps: list[int] = []
    for key in ("e1rm_max_reliable_reps", "e1rm_max_usable_reps"):
        if key not in load or load[key] is None:
            raise ValueError(f"thresholds config missing required key: load.{key}")
        caps.append(int(load[key]))
    reliable, usable = caps
    if reliable <= 0 or reliable > usable:
        raise ValueError(
            "load.e1rm_max_reliable_reps must be positive and not exceed "
            "load.e1rm_max_usable_reps"
        )
    return reliable, usable


MAX_RELIABLE_REPS, MAX_USABLE_REPS = _rep_caps()
EPLEY_DIVISOR = 30.0

# Version tag for stored or exported observations. Changing the formula or its inputs must
# change this string so a series can be recomputed without silently mixing methods.
E1RM_METHOD_VERSION = "epley_rir_v1"


@dataclass(frozen=True)
class E1RMEstimate:
    """An e1RM with its provenance. Never expose the value without the method."""

    value_kg: float
    method: str
    quality: str          # "ok" | "degraded"
    input_reps: int
    input_load_kg: float
    rir_used: int | None

    @property
    def is_usable(self) -> bool:
        return self.quality in {"ok", "degraded"}


def epley_denominator(reps: float, rir: float = 0.0) -> float:
    """The Epley denominator for `reps` at `rir`: 1 + (reps + RIR)/30.

    The single Python definition of the identity (the Rust core's
    `loads::epley_denominator` is its cross-language twin): an e1RM
    is load times this, a prescribed load is e1RM divided by it,
    and every re-solve ratio is a quotient of two denominators.
    Call sites must not restate the formula. The one deliberate
    exception is `prescribe.rust_validity`, which imports nothing
    from the package so its check stays independent. No float()
    cast: the vectorised caller (`features.derived`) passes pandas
    Series through the same arithmetic.
    """
    return 1.0 + (reps + rir) / EPLEY_DIVISOR


def epley(load_kg: float, reps: int) -> float:
    """Epley: load * (1 + reps/30). Assumes the set was taken to failure."""
    return float(load_kg) * epley_denominator(reps)


def epley_rir_adjusted(load_kg: float, reps: int, rir: int) -> float:
    """Epley with the RIR folded in: load * (1 + (reps + RIR)/30).

    Rationale: a set stopped 2 reps short of failure means 2 more reps were available,
    so the set is treated as reps+2 taken to failure. This is the standard practical
    convention and is an approximation — hence the separate method tag.
    """
    return float(load_kg) * epley_denominator(reps, rir)


def estimate_e1rm(
    load_kg: float | None,
    reps: int | None,
    rir: int | None = None,
    *,
    use_rir: bool = True,
    max_reliable_reps: int = MAX_RELIABLE_REPS,
    max_usable_reps: int = MAX_USABLE_REPS,
) -> E1RMEstimate | None:
    """Estimate e1RM, or return None when the inputs cannot support an estimate.

    Returns None (rather than 0 or NaN) for: missing load, missing reps, non-positive
    load, non-positive reps, or reps beyond `MAX_USABLE_REPS`. Callers must handle the
    None case explicitly, which is the point — a silent 0.0 in an e1RM column is far
    more damaging than a visible gap.
    """
    if load_kg is None or reps is None:
        return None
    if load_kg <= 0 or reps <= 0:
        return None
    if reps > max_usable_reps:
        return None

    quality = "ok" if reps <= max_reliable_reps else "degraded"

    # RIR is only used when it is a genuine observation in the allowed window. RIR 6 is
    # excluded upstream as a probable default (DQ-SENT-03); a missing RIR falls back to
    # the plain formula rather than an assumed value.
    if use_rir and rir is not None and 0 <= rir <= 5:
        value = epley_rir_adjusted(load_kg, int(reps), int(rir))
        return E1RMEstimate(
            value_kg=value,
            method="epley_plus_rir",
            quality=quality,
            input_reps=int(reps),
            input_load_kg=float(load_kg),
            rir_used=int(rir),
        )

    value = epley(load_kg, int(reps))
    return E1RMEstimate(
        value_kg=value,
        method="epley",
        quality=quality,
        input_reps=int(reps),
        input_load_kg=float(load_kg),
        rir_used=None,
    )


def load_for_reps(e1rm_kg: float, reps: int, rir: int) -> float:
    """Invert the RIR-adjusted Epley: the load that yields `e1rm` at `reps` left `rir`.

    The prescription engine must not invent arithmetic of its own (AGENTS.md §3.2), so the
    inverse lives next to the forward formula it inverts. It is an APPROXIMATION for the same
    reason the forward form is (ASSUMPTION-03): it assumes the RIR adjustment is linear.
    """
    if e1rm_kg <= 0:
        raise ValueError(f"e1RM must be positive, got {e1rm_kg}")
    return float(e1rm_kg) / epley_denominator(reps, rir)


def percent_of_e1rm(load_kg: float, e1rm_kg: float) -> float | None:
    """Load as a fraction of e1RM, or None when e1RM is unusable."""
    if not e1rm_kg or e1rm_kg <= 0:
        return None
    return float(load_kg) / float(e1rm_kg)

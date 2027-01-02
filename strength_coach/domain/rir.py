"""RIR semantics — the single source of truth for what an RIR value means.

Two recorded decisions drive this module:

**DEC-RIR-01 (RIR 6 = warmup).** The user confirmed that `RIR = 6` marks a *warm-up set*.
That is a much stronger statement than "unknown", and it changes what the value is
allowed to influence:

  * a warm-up set is not evidence of effort, so it must not enter RIR compliance scoring;
  * it must not contribute an RIR adjustment to e1RM (a warm-up extrapolated to a max is
    meaningless);
  * it must not count toward working-set volume, spinal dose, or progression decisions;
  * but it MUST still be visible — a large warm-up fraction is itself a coaching signal.

So `RIR 6` is reclassified from "suspect default" to a first-class `warmup` class, not
deleted.

**RIR 0 (DEC-RIR-06).** It stays `effort` class and is still flagged `suspect`, but it is no
longer a rule violation: it is legal to log, enters VBT calibration, and is the effort a
declared 3RM/5RM test carries. PRG-RIR-001 still discourages it and never targets it. The
suspect flag is the discouragement signal now, not a veto.

`RIR 5` is treated as a genuine effort rating (an easy working set), because nothing
indicates otherwise. That is an assumption, and it is the least consequential one here.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from strength_coach.utils import config_io

# DEC-RIR-01: this value labels a warm-up, not an effort level.
WARMUP_RIR: int = 6

# Top of the working effort scale (DEC-RIR-01/05): an absolute RIR
# target, floor, cap or window bound above this is not a working
# RIR at all. The resolver documents type it that way (schema v11
# `WorkingRir`, warm-ups stated as "warm_up"); Python validates
# the same invariant fail-fast wherever it emits or loads such a
# value, so the sentinel can only ever be stamped at the storage
# boundary. Deltas (bumps/adds) are distances, not targets, and
# are not bounded by this.
MAX_WORKING_RIR: int = 5


def is_working_rir(value: object) -> bool:
    """True when `value` states a working RIR target (int, 0..=5)."""
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 0 <= value <= MAX_WORKING_RIR
    )


def require_working_rir(value: object, where: str) -> int:
    """`value` as a working RIR int, or fail fast naming `where`.

    For absolute targets/floors/caps/window bounds only: a value
    above the working scale would target the warm-up sentinel
    (DEC-RIR-01), so it is malformed configuration/input, never
    clamped into range silently.
    """
    if isinstance(value, int) and not isinstance(value, bool) and is_working_rir(value):
        return value
    raise ValueError(
        f"{where} must be a working RIR from 0 to {MAX_WORKING_RIR}, "
        f"got {value!r} (a warm-up is not an effort target, DEC-RIR-01)"
    )

# Genuine effort observations. RIR 4 does not occur in the reference export at all, but it
# is a legitimate value on the scale and must not be special-cased.
EFFORT_RIR_VALUES: frozenset[int] = frozenset({0, 1, 2, 3, 4, 5})

# Logged effort that should be surfaced as a potential rule violation rather than trusted
# silently. The constitution forbids RIR 0 on main lifts (PRG-RIR-001, DEC-RIR-02).
SUSPECT_EFFORT_RIR: frozenset[int] = frozenset({0})

RIR_CLASSES = ("missing", "warmup", "effort")

# The allowed window on primary compounds is RIR 0-4 (PRG-RIR-001, DEC-RIR-06). RIR 0 is
# legal for logging, VBT calibration and declared tests, but is discouraged and never a
# prescription target; the target band stays 2-3. The window remains wider than the target
# because self-reported RIR is imprecise enough that a tight veto would punish estimation error.
ALLOWED_RIR_WINDOW: tuple[int, int] = (0, 4)

# DEC-WINDOW-01: the trap-bar deadlift originally carried its own tighter window (RIR 3-4) as
# extra spinal-fatigue caution. In practice the athlete trains it at ~RIR 2, which made the
# rule fire on 43% of trap-bar sets purely because of the window rather than the effort. The
# window is therefore amended to the default. The override *mechanism* is kept (empty) so a
# per-lift window remains a one-line config change rather than a code change.
PER_EXERCISE_RIR_TARGET: dict[str, tuple[int, int]] = {}


@dataclass(frozen=True)
class RirReading:
    """A classified RIR value. `value` is preserved even when the class is not 'effort'."""

    value: int | None
    klass: str          # "missing" | "warmup" | "effort"
    suspect: bool       # effort but outside the trusted band (RIR 0-1)
    source: str         # "logged" | "logged_warmup" | "missing"


def classify(value: int | float | None) -> RirReading:
    """Classify one RIR cell. Accepts None, floats and strings-with-numbers via float()."""
    if value is None:
        return RirReading(None, "missing", False, "missing")
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return RirReading(None, "missing", False, "missing")
    if numeric != numeric:  # NaN
        return RirReading(None, "missing", False, "missing")
    return _classify_number(numeric)


@lru_cache(maxsize=256)
def _classify_number(numeric: float) -> RirReading:
    """The reading for one number; a history holds few distinct RIR values."""
    rounded = int(round(numeric))
    if rounded == WARMUP_RIR:
        # DEC-RIR-01. Warm-up, not effort.
        return RirReading(rounded, "warmup", False, "logged_warmup")
    if rounded in EFFORT_RIR_VALUES:
        return RirReading(
            rounded, "effort", rounded in SUSPECT_EFFORT_RIR, "logged"
        )
    # Off-scale values (negative, 7+) are treated as unusable rather than guessed.
    return RirReading(None, "missing", False, "missing")


def is_warmup(value: int | float | None) -> bool:
    """True only for a confirmed warm-up marker (DEC-RIR-01)."""
    return classify(value).klass == "warmup"


def is_working_set(value: int | float | None) -> bool:
    """A set counts as working unless it is explicitly a warm-up or has no RIR.

    Note the asymmetry: a missing RIR does NOT make a set a warm-up. Assisting accessories
    are often logged without RIR and are still real work, so they remain working sets while
    being excluded from *effort* statistics.
    """
    return not is_warmup(value)


def is_effort(value: int | float | None) -> bool:
    return classify(value).klass == "effort"


def within_window(value: int | float | None, low: int, high: int) -> bool:
    """Whether a set sits inside a target window. Warm-ups and missing values never do."""
    reading = classify(value)
    if reading.klass != "effort" or reading.value is None:
        return False
    return low <= int(reading.value) <= high


def require_target_band(low: object, high: object) -> tuple[int, int]:
    """A target band that is ordered and inside the allowed window, or fail fast."""
    band = (
        require_working_rir(low, "vbt.target_rir_low"),
        require_working_rir(high, "vbt.target_rir_high"),
    )
    if not ALLOWED_RIR_WINDOW[0] <= band[0] <= band[1] <= ALLOWED_RIR_WINDOW[1]:
        raise ValueError(
            f"vbt.target_rir_low..high must be an ordered band inside RIR "
            f"{ALLOWED_RIR_WINDOW[0]}-{ALLOWED_RIR_WINDOW[1]}, got {band[0]}-{band[1]}"
        )
    return band


def committed_target(document: Mapping[str, Any] | None = None) -> tuple[int, int]:
    """The shipped target band, for callers that have no athlete profile to resolve.

    `settings-defaults.v1.yaml` owns the values; a profile override reaches the callers that
    resolve settings and pass the band in. `document` is that file already parsed, for a build
    that was handed its configuration.
    """
    raw = document if document is not None else config_io.load_yaml("settings_defaults")[0]
    defaults = raw["defaults"]
    return require_target_band(
        defaults["vbt.target_rir_low"], defaults["vbt.target_rir_high"]
    )


def target_for(exercise_id: str, default: tuple[int, int] | None = None) -> tuple[int, int]:
    """The RIR target for a lift: a per-lift override if configured, else `default`.

    `default` is the resolved `vbt.target_rir_low/high` band; without it the shipped band
    applies. A test holds the shipped band to PRG-RIR-001's declared numbers.
    """
    override = PER_EXERCISE_RIR_TARGET.get(str(exercise_id))
    if override is not None:
        return override
    return default if default is not None else committed_target()


def warmup_fraction(values) -> float:
    """Share of sets labelled warm-up. A coaching signal, not an error rate."""
    total = 0
    warmups = 0
    for value in values:
        total += 1
        if is_warmup(value):
            warmups += 1
    return warmups / total if total else 0.0

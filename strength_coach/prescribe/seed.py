"""Session-seed resolution shared by both prescription paths (issue #113 stage 3).

One seed model governs candidate ordering: the web-UI override wins, then a
stored snapshot seed reused by a regeneration of the same date/type, then
fresh entropy for a first prescribe. The resolved seed and its source are
stored in the generated-session snapshot, so any ordering can be replayed by
pinning the override to the stored value. Tests and benchmarks pin the seed
explicitly (or pin the entropy source in ``tests/conftest.py``); there is no
global RNG anywhere in selection.

The seed itself is mechanism, not policy: it carries no training judgement,
only reproducibility. The policy inputs it feeds (dwell target/tau/probability
and the exploration floor) stay in YAML/settings as before.
"""

from __future__ import annotations

import secrets

#: Seeds stay inside the JSON-safe integer range every consumer (Python,
#: Swift, the web UI) round-trips exactly. Mechanism, not policy.
SEED_MAX = 2**53 - 1

#: The pinned seed direct diagnostic/test/benchmark callers use when they do
#: not name one. Production builds never rely on it: they resolve override,
#: stored or entropy through :func:`resolve_seed`.
PINNED_SEED = 42


class SeedError(ValueError):
    """A supplied seed is outside the supported range."""


def validate_seed(seed: int) -> int:
    """Return ``seed`` unchanged, or raise :class:`SeedError`."""
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed <= SEED_MAX:
        raise SeedError(
            f"resolver seed must be an integer from 0 to {SEED_MAX}"
        )
    return seed


def _entropy_seed() -> int:
    """Fresh entropy for one first prescribe (53 bits, JSON-safe)."""
    return secrets.randbits(53)


def resolve_seed(explicit: int | None, override: int) -> tuple[int, str]:
    """The seed for one build and where it came from.

    The UI override wins (the owner's explicit pin for debugging), then a
    stored snapshot seed reused by a regeneration, then fresh entropy.
    ``explicit`` is the stored/explicit seed the adapter looked up; the
    source label says ``stored`` for both, matching the snapshot wording
    the Rust path already used.
    """
    if override is not None and int(override) >= 0:
        return validate_seed(int(override)), "override"
    if explicit is not None:
        return validate_seed(explicit), "stored"
    return _entropy_seed(), "entropy"

"""Shared session-seed model (issue #113 stage 3).

One seed per prescription on both resolver paths: UI override wins,
then the stored snapshot seed on regeneration, then fresh entropy
stored in the snapshot. Direct diagnostic callers pin instead.
"""

from __future__ import annotations

import pytest

from strength_coach.prescribe import resolver, rust_prescriber
from strength_coach.prescribe.evaluator import EvaluationInputs
from strength_coach.prescribe.seed import (
    PINNED_SEED,
    SEED_MAX,
    SeedError,
    resolve_seed,
    validate_seed,
)


def test_resolve_seed_precedence_and_bounds() -> None:
    assert resolve_seed(7, 42) == (42, "override")
    assert resolve_seed(7, -1) == (7, "stored")
    assert resolve_seed(None, 42) == (42, "override")
    # Entropy source is pinned to 42 by conftest; the label is what
    # production semantics depend on.
    assert resolve_seed(None, -1) == (42, "entropy")
    assert PINNED_SEED == 42
    assert validate_seed(SEED_MAX) == SEED_MAX
    for bad in (-1, 2**53, True, "42", 1.5):
        with pytest.raises(SeedError):
            validate_seed(bad)


def test_rust_prescriber_delegates_to_shared_seed_model() -> None:
    assert rust_prescriber.SEED_MAX == SEED_MAX
    assert rust_prescriber.resolve_seed(7, -1) == (7, "stored")
    with pytest.raises(resolver.ResolverBuildError):
        rust_prescriber.resolve_seed(2**53, -1)


def test_fingerprint_includes_seed_and_version() -> None:
    common = dict(
        for_date="2024-01-15",
        session_type="squat",
        assignment=(("squat_main", "ssb_squat"),),
        template_digest="t" * 64,
        policy_digest="p" * 64,
        catalogue_digest="c" * 64,
        stimulus_digest="s" * 64,
        inputs=EvaluationInputs(),
        resolved={},
        resolver_settings={},
        candidate_pools={"squat_main": ("ssb_squat",)},
    )
    assert resolver.PRESCRIPTION_INPUT_FINGERPRINT_VERSION == "prescription-input-v9"
    assert resolver.prescription_input_fingerprint(
        **common, seed=42
    ) != resolver.prescription_input_fingerprint(**common, seed=43)
    assert resolver.prescription_input_fingerprint(
        **common, seed=42
    ) == resolver.prescription_input_fingerprint(**common, seed=42)

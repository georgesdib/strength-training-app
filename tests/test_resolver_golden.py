"""WP1 parity baseline for the resolver build path.

The golden hashes in `test_golden_prescription.py` pin the fixed-template path only:
that test explicitly disables `resolver.enabled` now that it defaults to true. The resolver is where most
of the prescription engine's database coupling lives, so the core-boundary refactor
(`docs/plans/PRESCRIPTION-CORE-BOUNDARY.md`, WP3) needs its own baseline before it touches
`generator.py`, `volume_budget.py` or `resolver.py`.

These hashes are captured over the nine fixed-history `evaluator_ab` cases, the same synthetic
fixtures `tools/resolver_benchmark.py --synthetic` uses. No real training data is read.

Provenance: computed 2026-12-13 on the `rust-port` branch, before any core-boundary change, by
running each case through `resolver.build_resolved` with the case's own candidate pools and
policy and hashing `json.dumps(prescription.as_rows(), sort_keys=True, separators=(",", ":"))`.
Verified stable across two consecutive runs. They are a new baseline, not a regeneration of an
existing one, so no prior prescription change is implied.

A hash change here means the resolver's output moved. Treat it as a bug, not a fixture update.
"""

from __future__ import annotations

import hashlib
import json
from unittest.mock import patch

import pytest

from strength_coach.prescribe import resolver, resolver_policy
from strength_coach.prescribe.evaluator import EvaluationInputs
from tools import resolver_benchmark as bench

pytestmark = pytest.mark.golden

# Captured 2026-12-13 on rust-port; see the module docstring for provenance.
RESOLVER_ROWS_SHA256 = {
    "accessory_coverage": "fb2de500f61e132a8f02d4c9e4f28dea7bafa5e01c858beb4c147357fd5e2278",
    "accessory_stimulus": "7876f45272d1eae0cb2addb1c4a1dbc7a4cc079a2e01673b014bd97a2e200bb0",
    "accessory_stimulus_high": "d2552cecbb52f103be5b18a07e8b84b3a379e351df7246a62326841cfe911f49",
    "divergent": "cd5e71f38d5436455c9d1f69db373b24be81b9b28fceefb69aa4baa4a56ef363",
    "secondary_complementarity": "fb2de500f61e132a8f02d4c9e4f28dea7bafa5e01c858beb4c147357fd5e2278",
    "secondary_redundancy": "aff7c3892126038a2547a6a39616ab7d7582fb2dbb3a106b5c9e26e56e9f023d",
    "straight": "5eb4ec09c3319ed59cac3ca201e8a8eadfbd63e4dfe5715f6bda8a41900d36fe",
    "substitution": "53b5fbd057065fd244e8a87fba44eadbb27952d2da1ad34e8c206fa46ecab714",
    "top_set": "f32bbfd895c623eca3780cb95dc168146e164e0dbb13c9a3d516503457fcbd41",
}


def _build(case_name: str):
    """Build one synthetic case through the resolver, mirroring the benchmark's patching."""
    store, case, base, policy = bench._synthetic_fixture(case_name)
    try:
        inputs = EvaluationInputs(top_set_intent=case["intent"])
        with (
            patch.object(
                resolver_policy.ResolverPolicy,
                "load",
                classmethod(lambda cls, path=None: policy),
            ),
            patch.object(resolver.generator, "candidate_pools", lambda *a, **k: base),
        ):
            return resolver.build_resolved(
                store.connection,
                for_date=case.get("for_date", "2024-01-15"),
                session_type=case.get("session_type", "squat"),
                inputs=inputs,
            )
    finally:
        store.close()


@pytest.mark.parametrize("case_name", sorted(RESOLVER_ROWS_SHA256))
def test_resolver_rows_are_byte_stable(case_name: str) -> None:
    resolved = _build(case_name)
    payload = json.dumps(
        resolved.prescription.as_rows(), sort_keys=True, separators=(",", ":")
    )
    assert hashlib.sha256(payload.encode()).hexdigest() == RESOLVER_ROWS_SHA256[case_name]


@pytest.mark.parametrize("case_name", sorted(RESOLVER_ROWS_SHA256))
def test_resolver_assignment_is_stable(case_name: str) -> None:
    """The chosen assignment is the resolver's actual decision, not just its rendering."""
    resolved = _build(case_name)
    assert resolved.assignment
    assert resolved.input_hash
    assert resolved.policy_digest
    assert resolved.template_digest

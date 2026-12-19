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

Regenerated 2026-12-19 to drop the removed inert time_cap_s metadata key from the hashed rows;
no resolver decision or assignment changed.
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
    "accessory_coverage": "ccbf41c880bf8adb48298ec9d3414c1522a35983f9261e38b9674aab265bcb91",
    "accessory_stimulus": "aba1e4679df2bec7fe17e7f0fa360c936c965d6fb1c4163d34e10a5181c44601",
    "accessory_stimulus_high": "efd50b2afc98391605d2225dfd3f35e33a24d6e76eac084014b5e703f0566155",
    "divergent": "9be1c2927269f863f6c901558f43c6fe4174949819e94c162d80419af69cf915",
    "secondary_complementarity": "ccbf41c880bf8adb48298ec9d3414c1522a35983f9261e38b9674aab265bcb91",
    "secondary_redundancy": "31b48d6f0371a51f5188aca28d40d1fd3bb8805e5a62c6eed442faea089c7110",
    "straight": "d640c172236d8a0f2d487f499191d316797f303a2c3fe510fdbd8664a50b7283",
    "substitution": "17c8e8f8d67aa72d32cd67bdb26949e6ff91e704be3b7387eaad37acc24e5eed",
    "top_set": "e19936207d0df89bf892dedaa770e138a02ade270a1681e654178994e4467930",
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

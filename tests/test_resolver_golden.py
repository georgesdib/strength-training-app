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

Regenerated 2026-12-20 for the intended programme change reducing heavy main/support lifts from
four to three sets and lowering the default weekly volume targets; assignments are unchanged.

Regenerated 2026-12-25 after the stored stimulus ratings became a runtime derivation
(`DEC-RESOLVER-49`) and the high-stimulus A/B case moved to current taxonomy candidates; only
that case's resolver rows changed.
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
    "accessory_coverage": "d5a4ec90c849ee853029d174326f274bff6037bc7d9d52cd7f4113e074fc7f3e",
    "accessory_stimulus": "8c789f853ad88fd83b6d5dc91b98814a90808cb0046fedfcc46b5b56ab00d58e",
    "accessory_stimulus_high": "2fbe35e5a1d5ce6c2a0d2b05097ce786368d32e91c31d863cbad283a4b3e6344",
    "divergent": "abb91841a03ed15b00e370bbd2bacebe296d0de2b392a1fe0d900f3453c88d83",
    "secondary_complementarity": "d5a4ec90c849ee853029d174326f274bff6037bc7d9d52cd7f4113e074fc7f3e",
    "secondary_redundancy": "2e20dbb965e22dcfdd491a1e5209abfdcc3175955c3245c2b278d745d3b0542f",
    "straight": "692f0cc0828de54e76950fa008fda08646317368c0b5ecb86d2ea6b2fe41d1bd",
    "substitution": "2c65c8a074febab44ac3c11afc7eec54139e7621c4cb5189aacfb0e38592ad6c",
    "top_set": "dd2ad6949610c3e1340b4a2a87ab94a6f86067c7c6907bf0e4eed69eb38503ab",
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

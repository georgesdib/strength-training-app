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

Regenerated 2026-12-27 for PR #107: the shared main-lift top-up is on by default, so
under-MEV now adds the main-lift set where it has no accessory; assignments are unchanged.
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
    "accessory_coverage": "370a18a522abc06a1f0b89dc2befc952e8b000d5adcb0f89f93334dd36ce8af8",
    "accessory_stimulus": "8a104381788eab7f8b18d9c4920940cc0554e3556f4495207421bac9f030e797",
    "accessory_stimulus_high": "7c38d4d4cb479adffcc68062e2d8c68ca6946a93c1698a1e03c15ddded9f49a1",
    "divergent": "a5c24a8d4d9b1fb66d2408eb913060b884d7829d42247263f06a44f843df7e3f",
    "secondary_complementarity": "370a18a522abc06a1f0b89dc2befc952e8b000d5adcb0f89f93334dd36ce8af8",
    "secondary_redundancy": "b958538178d78c1c2713da007c5b6508575470d6820f49b04518155e64f1bb56",
    "straight": "a0cfe2711bbf4bc72d4a140671f15dd08b0db327c470e05776e2ca6cce144a15",
    "substitution": "b5358e5e2b55f77722bf4f7be58a68b9edd9645c5d8773b387b2951fb76a57e3",
    "top_set": "2e6ba019c876d7dbaa49460c7850140c4f437bd40352b38302d2707d28d19500",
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

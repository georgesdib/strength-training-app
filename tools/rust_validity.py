"""Re-export of the independent Rust-output validity checker (issue #80).

The checker lives in `strength_coach.prescribe.rust_validity` so the
flagged Rust prescriber can run it as its validity gate; the corpus
harness imports it from here. It imports nothing else from
`strength_coach`: the rules are restated from `rust/README.md`.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from strength_coach.prescribe.rust_validity import *  # noqa: E402,F403
from strength_coach.prescribe.rust_validity import (  # noqa: E402
    INFEASIBLE_CONSTRAINTS,
    SUPPORTED_SCHEMA_VERSION,
    Violation,
    hard_exclusion_reason,
    validate_output,
)

__all__ = [
    "INFEASIBLE_CONSTRAINTS",
    "SUPPORTED_SCHEMA_VERSION",
    "Violation",
    "hard_exclusion_reason",
    "validate_output",
]

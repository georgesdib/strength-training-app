"""CLI wrapper for the Rust-resolver input exporter (issue #80).

The exporter itself lives in `strength_coach.prescribe.rust_export` so the
flagged Rust prescriber can build the document in-process; this script is
the read-only command-line entry point over the same code:

    python tools/export_resolver_input.py --db /path/to/coach.db \
        --date 2027-01-04 --session-type squat --out /tmp/resolver-input.json

The output contains real history-derived facts when run against the real
database: write it to a local file, never commit it.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from strength_coach.prescribe.rust_export import *  # noqa: E402,F403
from strength_coach.prescribe.rust_export import (  # noqa: E402,F401
    _dwell_counts_as_of,
    _previous_choice,
    _spinal_base_cost,
    _spinal_spent_per_exposure,
    main,
)

if __name__ == "__main__":
    raise SystemExit(main())

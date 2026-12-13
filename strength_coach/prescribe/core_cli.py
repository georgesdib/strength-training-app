"""The command-line adapter for the prescription core.

`core.py` builds from a document and imports no database. Opening one is ambient work, so it
lives here: this module is the only place the command touches a store, and the import guard in
`tests/test_prescribe_core.py` keeps it that way.

`python -m strength_coach.prescribe.core` resolves to `core.main`, which delegates here.
"""

from __future__ import annotations

import argparse
import sys

from strength_coach.prescribe import core
from strength_coach.prescribe.templates import SESSION_TYPES


def main(argv: list[str] | None = None) -> int:
    """Parse the command line, build from a gathered document, print the result."""
    parser = argparse.ArgumentParser(
        prog="python -m strength_coach.prescribe.core",
        description=(
            "Build one prescription from the input document and print it. Read-only: this "
            "command never persists a calibration row."
        ),
    )
    parser.add_argument("--db", required=True, help="path to the SQLite store")
    parser.add_argument("--date", required=True, help="prescription date (YYYY-MM-DD)")
    parser.add_argument(
        "--session-type",
        required=True,
        choices=sorted(SESSION_TYPES),
        help="session identity to build",
    )
    parser.add_argument(
        "--pretty",
        action="store_true",
        help=(
            "indent the output for a human. The default is the canonical form, which is the "
            "one that is byte-stable and is what a parity diff compares."
        ),
    )
    parser.add_argument(
        "--e1rm-window-days",
        type=int,
        default=None,
        help="override the e1RM calibration window (default: the resolved setting)",
    )
    args = parser.parse_args(argv)

    from strength_coach.store import db

    store = db.Store(args.db)
    try:
        payload = core.run(
            store.connection,
            for_date=args.date,
            session_type=args.session_type,
            window_days=args.e1rm_window_days,
        )
    finally:
        store.close()
    sys.stdout.write(core.render(payload, pretty=args.pretty))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

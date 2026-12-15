"""The command-line adapter for the prescription core.

`core.py` builds from a document and imports no database. Opening one is ambient work, so it
lives here: this module is the only place the command touches a store, and the import guard in
`tests/test_prescribe_core.py` keeps it that way.

Two ways to run it:

- gather from a database and build (`--db/--date/--session-type`), optionally saving the
  gathered document with `--save-document`;
- replay a saved document with `--replay`, which opens no database and reads no `config/`.

`python -m strength_coach.prescribe.core` resolves to `core.main`, which delegates here.
"""

from __future__ import annotations

import argparse
import sys

from strength_coach.prescribe import core, document
from strength_coach.prescribe.templates import SESSION_TYPES


def _build_parser() -> argparse.ArgumentParser:
    """The command-line contract: gather, save, or replay."""
    parser = argparse.ArgumentParser(
        prog="python -m strength_coach.prescribe.core",
        description=(
            "Build one prescription from the input document and print it. Read-only: this "
            "command never persists a calibration row."
        ),
    )
    parser.add_argument("--db", help="path to the SQLite store (gather mode)")
    parser.add_argument("--date", help="prescription date (YYYY-MM-DD, gather mode)")
    parser.add_argument(
        "--session-type",
        choices=sorted(SESSION_TYPES),
        help="session identity to build (gather mode)",
    )
    parser.add_argument(
        "--save-document",
        metavar="FILE",
        help=(
            "write the gathered input document to FILE in the saved-document format, so it "
            "can be replayed later without the database"
        ),
    )
    parser.add_argument(
        "--replay",
        metavar="FILE",
        help=(
            "build from a saved document instead of a database. Reads no store and no config/"
        ),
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
    return parser


def _check_arguments(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Reject contradictory modes before any work starts."""
    if args.replay:
        conflicts = [
            flag
            for flag, value in (
                ("--db", args.db),
                ("--date", args.date),
                ("--session-type", args.session_type),
                ("--save-document", args.save_document),
                ("--e1rm-window-days", args.e1rm_window_days),
            )
            if value is not None
        ]
        if conflicts:
            parser.error(
                "--replay reads a saved document and cannot be combined with "
                + ", ".join(conflicts)
            )
        return
    missing = [
        flag
        for flag, value in (
            ("--db", args.db),
            ("--date", args.date),
            ("--session-type", args.session_type),
        )
        if value is None
    ]
    if missing:
        parser.error("the following arguments are required: " + ", ".join(missing))


def main(argv: list[str] | None = None) -> int:
    """Parse the command line, build from the document, and print the result."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    _check_arguments(parser, args)

    if args.replay:
        saved = document.read(args.replay)
        payload = core.prescription_payload(core.build_from_inputs(saved))
        sys.stdout.write(core.render(payload, pretty=args.pretty))
        return 0

    from strength_coach.store import db

    store = db.Store(args.db)
    try:
        gathered = core.document_for(
            store.connection,
            for_date=args.date,
            session_type=args.session_type,
            window_days=args.e1rm_window_days,
        )
        if args.save_document:
            document.write(args.save_document, gathered)
        payload = core.prescription_payload(core.build_from_inputs(gathered))
    finally:
        store.close()
    sys.stdout.write(core.render(payload, pretty=args.pretty))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

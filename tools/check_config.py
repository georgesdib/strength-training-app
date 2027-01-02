#!/usr/bin/env python3
"""Check this machine's configuration and saved settings with the resolver core (issue #172).

Run it on the machine that serves the app, from the web service's folder, before a deploy:

    .venv/bin/python tools/check_config.py data/coach.db

It prints the name of each document and key the core does not accept, never a value: the local
files and the saved settings are private. The database is opened read-only. The exit code is 0
when everything is accepted, 1 when something is not, and 2 when the core itself cannot run.
"""

from __future__ import annotations

import datetime
import sqlite3
import sys
from pathlib import Path

from strength_coach import core_config
from strength_coach.prescribe.volume_budget import BudgetConfig
from strength_coach.store import repositories


def refused(conn: sqlite3.Connection, day: str) -> list[str]:
    """The names the core does not accept for the settings in force on a day."""
    try:
        config = core_config.for_connection(conn, day)
        if config.policy_errors:
            return [f"{problem.document}  {problem.key}" for problem in config.policy_errors]
        BudgetConfig.for_config(config)
    except core_config.CoreConfigError as exc:
        if not exc.problems:
            raise
        return [f"{problem.document}  {problem.key}" for problem in exc.problems]
    except ValueError:
        return ["volume  budget (a part only the old Python resolver reads)"]
    return []


def main() -> int:
    source = Path(sys.argv[1] if len(sys.argv) > 1 else "data/coach.db")
    if not source.is_file():
        print(f"database not found: {source}")
        return 2
    conn = sqlite3.connect(f"file:{source.resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        today = datetime.date.today().isoformat()
        days = {today} | {
            str(row["effective_from"]) for row in repositories.settings_profile_history(conn)
        }
        found = {day: names for day in sorted(days) if (names := refused(conn, day))}
    except core_config.CoreConfigError as exc:
        print(exc)
        return 2
    finally:
        conn.close()
    for day, names in found.items():
        print(f"not accepted from {day}{' (today)' if day == today else ''}:")
        for name in names:
            print(f"  {name}")
    if not found:
        print(f"accepted: {len(core_config.document_paths())} documents, {len(days)} dates")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())

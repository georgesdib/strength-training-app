"""Run a passive WAL checkpoint and a lightweight SQLite integrity check."""

from __future__ import annotations

from strength_coach.store import db


def main() -> int:
    with db.Store() as store:
        result = db.maintain(store.connection)
    print(f"SQLite maintenance complete: integrity={result['integrity']}, "
          f"checkpoint={result['checkpoint']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Replay the resolver with and without the injury preference on past dates.

Read-only counterfactual: the source database is copied with SQLite's backup API, the copy is
used for every build, and nothing is written back. For each date in the window where a region is
active, the resolver is built twice -- once with
`resolver.injury_preference.enabled` off and once with it on -- and the two complete assignments
are compared. This is a calibration and sanity check, not evidence that sparing a region improves
recovery or performance.

    python tools/injury_preference_shadow.py --db data/coach.db --weeks 12
    python tools/injury_preference_shadow.py --weeks 4 --limit 5 --json shadow.json
    python tools/injury_preference_shadow.py --dry-run

The runs are expensive because each date is a full resolver build; start with `--dry-run` or
`--limit` before running the whole window.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import sqlite3
import sys
import tempfile
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any

from strength_coach.features import injury_preference, injury_signal
from strength_coach.prescribe import resolver as resolver_mod
from strength_coach.prescribe import resolver_settings, schedule
from strength_coach.prescribe.evaluator import EvaluationInputs
from strength_coach.store import db


class NoSessionAvailable(RuntimeError):
    """No full session type can be built for the date under the current constraints."""

    def __init__(self, failures: list[str]) -> None:
        self.failures = tuple(failures)
        super().__init__("; ".join(failures))


def _copy_database(source: Path) -> tuple[Path, tempfile.TemporaryDirectory]:
    """SQLite backup, not a file copy, so a WAL database cannot miss committed pages."""
    staging = tempfile.TemporaryDirectory(prefix="injury-shadow-")
    target = Path(staging.name) / "coach.db"
    with (
        sqlite3.connect(f"file:{source}?mode=ro", uri=True) as origin,
        sqlite3.connect(target) as copy,
    ):
        origin.backup(copy)
    return target, staging


def _date_range(until: dt.date, weeks: int) -> list[dt.date]:
    start = until - dt.timedelta(days=weeks * 7)
    return [start + dt.timedelta(days=offset) for offset in range((until - start).days + 1)]


def _active_regions(conn, day: str) -> tuple[str, ...]:
    signal = injury_signal.compute(conn, day)
    return tuple(signal.active_regions)


def _summary_row(
    day: str,
    active: tuple[str, ...],
    session_type: str,
    off,
    on,
) -> dict[str, Any]:
    off_main_slot = off.pools.main_slot.id if off.pools.main_slot is not None else None
    on_main_slot = on.pools.main_slot.id if on.pools.main_slot is not None else None
    off_main = dict(off.assignment).get(off_main_slot) if off_main_slot else None
    on_main = dict(on.assignment).get(on_main_slot) if on_main_slot else None
    off_components = off.beam.best.components if off.beam.best else None
    on_components = on.beam.best.components if on.beam.best else None
    off_top = off.prescription.notes.get("top_set") or {}
    on_top = on.prescription.notes.get("top_set") or {}
    # Compute the load for both prescriptions even when the setting is off: the off build
    # deliberately skips the term, but the comparison needs the same measurement on both.
    off_load = injury_preference.regional_load(off.prescription)
    on_load = injury_preference.regional_load(on.prescription)
    main_pool = list(on.pools.pools.get(off_main_slot, ())) if off_main_slot else []
    changed_slots = [
        slot
        for slot, exercise in dict(off.assignment).items()
        if dict(on.assignment).get(slot) != exercise
    ]
    return {
        "date": day,
        "active_regions": list(active),
        "session_type": session_type,
        "main_slot": off_main_slot,
        "main_off": off_main,
        "main_on": on_main,
        "main_changed": off_main != on_main,
        "main_pool": main_pool,
        "changed_slots": changed_slots,
        "any_changed": bool(changed_slots),
        "injury_load_off": round(off_load.load, 6),
        "injury_load_on": round(on_load.load, 6),
        "injury_region": on_load.region,
        "score_off": off.beam.best.score if off.beam.best else None,
        "score_on": on.beam.best.score if on.beam.best else None,
        "volume_error_off": round(off_components.volume_error, 6) if off_components else None,
        "volume_error_on": round(on_components.volume_error, 6) if on_components else None,
        "time_over_off": off_components.time_over_minutes if off_components else None,
        "time_over_on": on_components.time_over_minutes if on_components else None,
        "top_set_off": {
            "status": off_top.get("status"),
            "reason_code": off_top.get("reason_code"),
        },
        "top_set_on": {
            "status": on_top.get("status"),
            "reason_code": on_top.get("reason_code"),
        },
    }


def _build_pair(conn, day: str, settings):
    """Build the off/on pair, trying another session type if the scheduled one cannot be shaped."""
    scheduled = None
    try:
        scheduled = schedule.next_session_type(conn, day)
    except Exception:  # no available session is not fatal to the replay
        scheduled = None
    order = [type_ for type_ in (scheduled, *schedule.SESSION_TYPES) if type_]
    order = list(dict.fromkeys(order))
    failures: list[str] = []
    inputs = EvaluationInputs()
    for session_type in order:
        try:
            off = resolver_mod.build_resolved(
                conn,
                for_date=day,
                session_type=session_type,
                inputs=inputs,
                settings=replace(settings, injury_preference_enabled=False),
                seed=42,
            )
            on = resolver_mod.build_resolved(
                conn,
                for_date=day,
                session_type=session_type,
                inputs=inputs,
                settings=replace(settings, injury_preference_enabled=True),
                seed=42,
            )
            return session_type, scheduled, off, on, None
        except Exception as exc:  # try the next session type
            failures.append(f"{session_type}: {type(exc).__name__}: {exc}")
    raise NoSessionAvailable(failures)


def _run(args: argparse.Namespace) -> int:
    source = Path(args.db)
    if not source.exists():
        print(f"database not found: {source}", file=sys.stderr)
        return 2
    until = dt.date.fromisoformat(args.until) if args.until else dt.date.today() - dt.timedelta(days=1)
    days = _date_range(until, args.weeks)
    target, staging = _copy_database(source)
    rows: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    unavailable: list[dict[str, str]] = []
    active_days = 0
    evaluated = 0
    try:
        with contextlib.closing(db.Store(str(target))) as store:
            conn = store.connection
            if not resolver_settings.ResolverSettings.load(conn, until.isoformat()).enabled:
                print("resolver is disabled in this database; nothing to replay", file=sys.stderr)
                return 2
            for _index, day in enumerate(days, start=1):
                day_text = day.isoformat()
                active = _active_regions(conn, day_text)
                if not active:
                    continue
                active_days += 1
                if args.dry_run:
                    print(f"{day_text}  active={','.join(active)}")
                    continue
                if args.limit is not None and evaluated >= args.limit:
                    continue
                try:
                    settings = resolver_settings.ResolverSettings.load(conn, day_text)
                    if not settings.enabled:
                        continue
                    session_type, scheduled, off, on, _failure = _build_pair(
                        conn, day_text, settings
                    )
                    row = _summary_row(day_text, active, session_type, off, on)
                    row["scheduled_session_type"] = scheduled
                    row["session_fallback"] = session_type != scheduled
                    rows.append(row)
                    evaluated += 1
                    if not args.quiet:
                        marker = "" if session_type == scheduled else f" (fallback from {scheduled})"
                        print(
                            f"{day_text} {session_type}{marker}: "
                            f"{row['main_off']} -> {row['main_on']} "
                            f"load {row['injury_load_off']} -> {row['injury_load_on']}"
                        )
                except NoSessionAvailable as exc:
                    unavailable.append({"date": day_text, "reason": str(exc)})
                    if not args.quiet:
                        print(f"{day_text} no full session available: {exc}", file=sys.stderr)
                except Exception as exc:  # report the date, keep the replay going
                    errors.append({"date": day_text, "error": f"{type(exc).__name__}: {exc}"})
                    if not args.quiet:
                        print(f"{day_text} skipped: {type(exc).__name__}: {exc}", file=sys.stderr)
    finally:
        staging.cleanup()

    changed = [row for row in rows if row["any_changed"]]
    main_changed = [row for row in rows if row["main_changed"]]
    transitions = Counter(
        f"{row['main_off']} -> {row['main_on']}" for row in main_changed
    )
    report = {
        "generated_at": dt.datetime.now(dt.UTC).isoformat(),
        "source": str(source),
        "weeks": args.weeks,
        "until": until.isoformat(),
        "active_days": active_days,
        "evaluated_days": evaluated,
        "errors": errors,
        "unavailable_dates": unavailable,
        "session_fallback_days": sum(
            1 for row in rows if row.get("session_fallback")
        ),
        "any_change_days": len(changed),
        "main_change_days": len(main_changed),
        "main_transitions": dict(transitions),
        "rows": rows,
    }
    if args.json:
        Path(args.json).write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"wrote {args.json}")
    if args.dry_run:
        print(f"{active_days} active day(s) in {args.weeks} week(s)")
        return 0
    print(
        f"active days: {active_days}; evaluated: {evaluated}; "
        f"main changes: {len(main_changed)}; any changes: {len(changed)}; "
        f"session fallbacks: {report['session_fallback_days']}; "
        f"no-session: {len(unavailable)}; errors: {len(errors)}"
    )
    return 0 if not errors else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="data/coach.db", help="source database (never written)")
    parser.add_argument("--weeks", type=int, default=12, help="lookback window in weeks")
    parser.add_argument("--until", help="last date to replay (default: yesterday)")
    parser.add_argument("--limit", type=int, help="maximum active dates to evaluate")
    parser.add_argument("--dry-run", action="store_true", help="list active dates only")
    parser.add_argument("--json", help="write the full report to this path")
    parser.add_argument("--quiet", action="store_true", help="suppress per-date lines")
    return _run(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())

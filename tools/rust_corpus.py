"""P3 corpus harness: Rust resolver vs Python over recent actual sessions.

Issue #80, owner decisions for P3: corpus = the last 36 actual sessions
(gaps included, nothing filtered for thin history), Python comparison =
re-run ``engine.build_prescription`` as-of each session date/type, Rust
primary run on a fixed dwell seed plus entropy repeats (seed omitted),
load deltas bucketed exact / one-increment / within-5% / beyond-5%, and a
budget verdict from measured nodes (see ``budget_verdict``).

Per session, as-of that date and session type:

1. export a resolver input document reusing ``tools/export_resolver_input.py``
   (the same code path as the standalone exporter, not a copy);
2. run the Rust CLI on it (fixed seed), validate the output independently
   with ``tools/rust_validity.py``, and time it;
3. re-run Python ``build_prescription`` as-of, and time it;
4. classify the divergence and bucket the load deltas;
5. repeat Rust with entropy (no seed) and, when the node budget bound,
   re-run with a raised budget in the input document to check whether the
   best-so-far selection equals the exhaustive winner.

Read-only throughout: the database is opened ``mode=ro`` with
``PRAGMA query_only=ON``, the exporter writes nothing, and the Python
build is given a ``pending=[]`` sink so its VBT calibration targets are
computed but never persisted. Nothing here changes production behaviour.

The report (Markdown + JSON in ``--out-dir``) contains real
history-derived selections and loads when run against the real database:
share it with the owner, never commit it. Committed fixtures stay
synthetic.

    cargo build --manifest-path rust/Cargo.toml --release --locked -p resolver-cli
    python tools/rust_corpus.py --db /path/to/coach.db \
        --rust-cli rust/target/release/resolver-cli \
        --out-dir /tmp/rust-corpus-report
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import importlib.util
import json
import math
import sqlite3
import statistics
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_tool_module(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


exporter = _load_tool_module("export_resolver_input")
validity = _load_tool_module("rust_validity")

from strength_coach.prescribe import engine, templates  # noqa: E402

CATEGORIES = (
    "identical",
    "different_valid",
    "rust_invalid",
    "rust_infeasible_python_ok",
    "python_failed_rust_ok",
    "both_failed",
    "export_failed",
    # Export refused because the athlete profile had no session target
    # yet (max_session_minutes unset as-of): no resolver history to
    # judge, excluded from divergence/time statistics.
    "pre_profile",
)
LOAD_BUCKETS = ("exact", "one_increment", "within_5pct", "beyond_5pct", "incomparable")


# ---------------------------------------------------------------------------
# Corpus selection
# ---------------------------------------------------------------------------


def select_sessions(conn: sqlite3.Connection, count: int) -> dict[str, Any]:
    """The last ``count`` actual sessions, chronological, gaps included.

    Actual = a non-voided ``session`` row of a known session type with at
    least one working set. Everything else (unknown/derived types, voided,
    no working sets, unparseable dates) is counted as excluded, never
    silently dropped from the accounting. Thin history is graceful: fewer
    than ``count`` sessions simply yields a smaller corpus, noted in the
    report.
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(session)")}
    voided_expr = "COALESCE(voided, 0)" if "voided" in columns else "0"
    rows = conn.execute(
        f"""
        SELECT session_id, occurred_on, session_type, {voided_expr} AS voided,
               EXISTS (
                   SELECT 1 FROM clean_set
                    WHERE clean_set.session_id = session.session_id
                      AND clean_set.is_working_set = 1
               ) AS has_working_sets
          FROM session
         ORDER BY occurred_on, session_id
        """
    ).fetchall()
    excluded: Counter[str] = Counter()
    actual: list[dict[str, Any]] = []
    for row in rows:
        session_id, occurred_on, session_type, voided, has_working = row
        try:
            date = dt.date.fromisoformat(str(occurred_on))
        except ValueError:
            excluded["unparseable_date"] += 1
            continue
        if voided:
            excluded["voided"] += 1
            continue
        if session_type not in templates.SESSION_TYPES:
            excluded[f"session_type:{session_type}"] += 1
            continue
        if not has_working:
            excluded["no_working_sets"] += 1
            continue
        actual.append(
            {
                "session_id": str(session_id),
                "date": date.isoformat(),
                "session_type": str(session_type),
            }
        )
    selected = actual[-count:] if count > 0 else []
    previous_date: dt.date | None = None
    if selected and len(actual) > len(selected):
        previous_date = dt.date.fromisoformat(actual[-len(selected) - 1]["date"])
    for session in selected:
        date = dt.date.fromisoformat(session["date"])
        session["gap_days_from_previous_actual"] = (
            (date - previous_date).days if previous_date is not None else None
        )
        previous_date = date
    return {
        "sessions": selected,
        "actual_total": len(actual),
        "excluded": dict(sorted(excluded.items())),
        "requested": count,
    }


def open_read_only(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


# ---------------------------------------------------------------------------
# Running the two resolvers
# ---------------------------------------------------------------------------


def run_rust_cli(
    cli: Path, document: dict[str, Any], *, timeout_seconds: float
) -> dict[str, Any]:
    """One Rust CLI run: JSON in on stdin, JSON out on stdout, timed."""
    started = time.perf_counter()
    try:
        proc = subprocess.run(
            [str(cli)],
            input=json.dumps(document),
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "seconds": time.perf_counter() - started,
            "exit_code": None,
            "output": None,
            "error": f"rust CLI timed out after {timeout_seconds:.0f}s",
        }
    except OSError as exc:
        return {
            "ok": False,
            "seconds": time.perf_counter() - started,
            "exit_code": None,
            "output": None,
            "error": f"rust CLI could not run: {exc}",
        }
    seconds = time.perf_counter() - started
    try:
        output = json.loads(proc.stdout)
    except (json.JSONDecodeError, TypeError):
        return {
            "ok": False,
            "seconds": seconds,
            "exit_code": proc.returncode,
            "output": None,
            "error": (
                f"rust CLI exit {proc.returncode}, stdout not JSON: "
                f"{proc.stdout[:200]!r} stderr: {proc.stderr[-500:]!r}"
            ),
        }
    return {
        "ok": True,
        "seconds": seconds,
        "exit_code": proc.returncode,
        "output": output,
        "error": None,
        "stderr_tail": proc.stderr[-500:],
    }


def run_python(conn: sqlite3.Connection, *, for_date: str, session_type: str, seed: int = 42) -> dict[str, Any]:
    """Re-run the production build as-of, timed, persisting nothing.

    ``pending=[]`` is the calibration sink: the build computes its VBT
    targets into the list instead of persisting them, so the read-only
    connection is never asked to write. The in-process result cache is
    cleared first so the timing is a build, not a cache hit. The stored
    resolver flag decides the path, exactly as production would have.
    """
    engine.clear_prescription_cache()
    started = time.perf_counter()
    try:
        prescription = engine.build_prescription(
            conn, for_date=for_date, session_type=session_type, pending=[],
            rust_seed=seed,
        )
    except Exception as exc:
        return {
            "ok": False,
            "seconds": time.perf_counter() - started,
            "error": f"{type(exc).__name__}: {exc}",
            "items": [],
        }
    items = [
        {
            "order_index": item.order_index,
            "exercise_id": item.exercise_id,
            "sets": item.sets,
            "reps_low": item.reps_low,
            "reps_high": item.reps_high,
            "rir_target": item.rir_target,
            "load_kg": item.load_kg,
            "rounding_increment_kg": item.rounding_increment_kg,
            "load_basis": item.load_basis,
            "unknown_load_reason": item.unknown_load_reason,
            "load_factor": item.load_factor,
            "e1rm_kg": item.e1rm_kg,
            "set_groups": [
                {
                    "role": group.role,
                    "sets": group.sets,
                    "reps_low": group.reps_low,
                    "reps_high": group.reps_high,
                    "rir_target": group.rir_target,
                    "load_kg": group.load_kg,
                }
                for group in item.set_groups
            ],
            "warmups": [
                {"load_kg": warmup.load_kg, "reps": warmup.reps}
                for warmup in item.warmup
            ],
        }
        for item in prescription.items
    ]
    return {
        "ok": True,
        "seconds": time.perf_counter() - started,
        "error": None,
        "items": items,
        "fallback_level": prescription.fallback_level,
        "issues": list(prescription.issues),
        "warnings": list(prescription.warnings),
    }


# ---------------------------------------------------------------------------
# Comparison and divergence classification
# ---------------------------------------------------------------------------


def load_bucket(
    rust_load: float | None, python_load: float | None, increment: float | None
) -> str:
    """Bucket one load delta: exact / one-increment / 5% / beyond / n/a."""
    if rust_load is None or python_load is None:
        return "both_unknown" if rust_load is None and python_load is None else "incomparable"
    delta = abs(rust_load - python_load)
    if delta <= 1e-9:
        return "exact"
    if increment is not None and increment > 0 and delta <= increment + 1e-9:
        return "one_increment"
    scale = max(abs(python_load), abs(rust_load))
    if scale > 0 and delta / scale <= 0.05:
        return "within_5pct"
    return "beyond_5pct"


def _candidate_index(document: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    index: dict[tuple[str, str], dict[str, Any]] = {}
    for slot in document.get("slots") or []:
        for candidate in slot.get("candidates") or []:
            index[(slot["id"], candidate["exercise_id"])] = candidate
    return index


def compare_loads(
    document: dict[str, Any],
    rust_assignment: list[dict[str, Any]],
    python_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Load deltas aligned by exercise occurrence (Python items carry no
    slot id, so the nth Rust use of an exercise pairs with the nth Python
    use). Beyond-5% rows carry both sides' modifier reasons."""
    candidates = _candidate_index(document)
    python_by_exercise: dict[str, list[dict[str, Any]]] = {}
    for item in python_items:
        python_by_exercise.setdefault(item["exercise_id"], []).append(item)
    seen: Counter[str] = Counter()
    comparisons: list[dict[str, Any]] = []
    for entry in rust_assignment:
        exercise_id = entry["exercise_id"]
        occurrence = seen[exercise_id]
        seen[exercise_id] += 1
        pool = python_by_exercise.get(exercise_id) or []
        python_item = pool[occurrence] if occurrence < len(pool) else None
        candidate = candidates.get((entry["slot_id"], exercise_id)) or {}
        increment = candidate.get("load_increment_kg")
        if increment is None and python_item is not None:
            increment = python_item.get("rounding_increment_kg")
        rust_load = entry.get("load_kg")
        python_load = python_item.get("load_kg") if python_item else None
        bucket = (
            load_bucket(rust_load, python_load, increment)
            if python_item is not None
            else "incomparable"
        )
        delta = (
            rust_load - python_load
            if rust_load is not None and python_load is not None
            else None
        )
        comparisons.append(
            {
                "slot_id": entry["slot_id"],
                "exercise_id": exercise_id,
                "rust_load_kg": rust_load,
                "python_load_kg": python_load,
                "delta_kg": delta,
                "delta_pct": (
                    delta / python_load * 100.0
                    if delta is not None and python_load
                    else None
                ),
                "increment_kg": increment,
                "bucket": bucket,
                "rust_modifier_reasons": entry.get("modifier_reasons") or [],
                "rust_load_unknown_reason": entry.get("load_unknown_reason"),
                "rust_adjusted_e1rm_kg": entry.get("adjusted_e1rm_kg"),
                "python_load_basis": python_item.get("load_basis") if python_item else None,
                "python_unknown_load_reason": (
                    python_item.get("unknown_load_reason") if python_item else None
                ),
                "python_load_factor": python_item.get("load_factor") if python_item else None,
                "python_e1rm_kg": python_item.get("e1rm_kg") if python_item else None,
                "in_python": python_item is not None,
            }
        )
    return comparisons


def _first_diverging_step(
    document: dict[str, Any],
    rust_output: dict[str, Any],
    python_items: list[dict[str, Any]],
    load_comparisons: list[dict[str, Any]],
) -> str | None:
    """First hierarchy step where the two selections diverge, if the
    diagnostics determine it; otherwise an explicit not-determinable note.

    Determinable: identical selection with load/structure differences
    (post-selection), a Python exercise outside every Rust pool (pool
    step), or one the Rust diagnostics hard-excluded (eligibility/dwell
    step, with the reason). The evaluator hierarchy itself is not
    determinable from the Rust quality key alone — the Python build
    exposes no quality key to compare component by component — so that
    case says so instead of guessing a component.
    """
    rust_sequence = [e["exercise_id"] for e in rust_output.get("assignment") or []]
    python_sequence = [item["exercise_id"] for item in python_items]
    if rust_sequence == python_sequence:
        differing = [
            c for c in load_comparisons if c["bucket"] not in ("exact", "both_unknown")
        ]
        if differing:
            return "load (post-selection: same exercises, loads differ)"
        return "structure (post-selection: same exercises and loads, sets/reps/RIR differ)"
    pools: dict[str, list[str]] = {}
    for slot in document.get("slots") or []:
        for candidate in slot.get("candidates") or []:
            pools.setdefault(candidate["exercise_id"], []).append(slot["id"])
    exclusions = {
        (e["slot_id"], e["exercise_id"]): e["reason"]
        for e in (rust_output.get("diagnostics") or {}).get("exclusions") or []
    }
    assignment = rust_output.get("assignment") or []
    for position, python_exercise in enumerate(python_sequence):
        if position < len(rust_sequence) and rust_sequence[position] == python_exercise:
            continue
        if python_exercise not in pools:
            return (
                f"candidate pool: Python chose {python_exercise}, which is in "
                "no Rust slot pool"
            )
        slot_at_position = (
            assignment[position]["slot_id"] if position < len(assignment) else None
        )
        reason = exclusions.get((slot_at_position, python_exercise))
        if reason is None:
            reason = next(
                (
                    exclusions[(slot_id, python_exercise)]
                    for slot_id in pools[python_exercise]
                    if (slot_id, python_exercise) in exclusions
                ),
                None,
            )
        if reason is not None:
            step = "dwell cap" if reason == "dwell_cap" else "eligibility"
            return (
                f"{step}: Python chose {python_exercise}, hard-excluded in "
                f"the Rust document ({reason})"
            )
        break
    return (
        "evaluator hierarchy: exact step not determinable from diagnostics "
        "alone (the Python build exposes no quality key; the Rust quality "
        "key is recorded per session)"
    )


def classify(
    document: dict[str, Any],
    rust: dict[str, Any],
    violations: list[Any],
    python: dict[str, Any],
) -> dict[str, Any]:
    """Divergence category for one session, with its evidence."""
    output = rust.get("output") or {}
    status = output.get("status")
    result: dict[str, Any] = {
        "rust_status": status,
        "python_ok": bool(python.get("ok")),
        "first_diverging_step": None,
        "load_comparisons": [],
        "selection_identical": False,
    }
    if not rust.get("ok") or status == "error" or violations:
        result["category"] = "rust_invalid"
        return result
    if status == "infeasible":
        result["category"] = (
            "rust_infeasible_python_ok" if python.get("ok") else "both_failed"
        )
        result["infeasibility"] = output.get("infeasibility")
        return result
    if not python.get("ok"):
        result["category"] = "python_failed_rust_ok"
        return result

    assignment = output.get("assignment") or []
    items = python.get("items") or []
    comparisons = compare_loads(document, assignment, items)
    result["load_comparisons"] = comparisons
    rust_sequence = [e["exercise_id"] for e in assignment]
    python_sequence = [item["exercise_id"] for item in items]
    result["selection_identical"] = rust_sequence == python_sequence
    structure_identical = result["selection_identical"] and all(
        entry.get("sets") == item.get("sets")
        and entry.get("reps_low") == item.get("reps_low")
        and entry.get("reps_high") == item.get("reps_high")
        and entry.get("effective_rir") == item.get("rir_target")
        for entry, item in zip(assignment, items, strict=True)
    )
    loads_identical = all(
        c["bucket"] in ("exact", "both_unknown") for c in comparisons
    )
    if structure_identical and loads_identical:
        result["category"] = "identical"
    else:
        result["category"] = "different_valid"
        result["first_diverging_step"] = _first_diverging_step(
            document, output, items, comparisons
        )
    return result


# ---------------------------------------------------------------------------
# Per-session run
# ---------------------------------------------------------------------------


def _selection(output: dict[str, Any] | None) -> list[str]:
    if not output or output.get("status") != "resolved":
        return []
    return [entry["exercise_id"] for entry in output.get("assignment") or []]


def _search_stats(output: dict[str, Any] | None) -> dict[str, Any]:
    if not output:
        return {}
    return (output.get("diagnostics") or {}).get("search") or {}


def run_session(
    conn: sqlite3.Connection,
    session: dict[str, Any],
    *,
    rust_cli: Path,
    seed: int,
    entropy_repeats: int,
    node_budget: int | None,
    raised_budget_multiplier: int,
    rust_timeout_seconds: float,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "date": session["date"],
        "session_type": session["session_type"],
        "session_id": session["session_id"],
        "gap_days_from_previous_actual": session.get("gap_days_from_previous_actual"),
        "notes": [],
    }
    started = time.perf_counter()
    try:
        document = exporter.build_document(
            conn,
            for_date=session["date"],
            session_type=session["session_type"],
            seed=seed,
            node_budget=node_budget,
        )
    except Exception as exc:
        record.update(
            category=(
                "pre_profile"
                if "max_session_minutes" in str(exc)
                else "export_failed"
            ),
            export_seconds=time.perf_counter() - started,
            export_error=f"{type(exc).__name__}: {exc}",
            rust=None,
            python=None,
        )
        return record
    record["export_seconds"] = time.perf_counter() - started
    record["pool_sizes"] = {
        slot["id"]: len(slot.get("candidates") or [])
        for slot in document.get("slots") or []
    }
    record["node_budget"] = (document.get("settings") or {}).get("node_budget")

    rust = run_rust_cli(rust_cli, document, timeout_seconds=rust_timeout_seconds)
    output = rust.get("output") or {}
    violations = (
        validity.validate_output(document, output) if rust.get("ok") else []
    )
    record["rust"] = {
        "ok": rust["ok"],
        "seconds": rust["seconds"],
        "exit_code": rust["exit_code"],
        "error": rust["error"],
        "status": output.get("status"),
        "selection": _selection(output),
        "assignment": output.get("assignment") or [],
        "search": _search_stats(output),
        "quality_key": (output.get("diagnostics") or {}).get("quality_key"),
        "warnings": output.get("warnings") or [],
        "infeasibility": output.get("infeasibility"),
        # Per-candidate exclusion reasons: without these an infeasible
        # session cannot be diagnosed from the report alone (P3).
        "exclusions": (output.get("diagnostics") or {}).get("exclusions") or [],
        "violations": [v.as_dict() for v in violations],
    }

    python = run_python(
        conn, for_date=session["date"], session_type=session["session_type"],
        seed=seed,
    )
    record["python"] = python
    record.update(classify(document, rust, violations, python))

    entropy: list[dict[str, Any]] = []
    for _ in range(max(0, entropy_repeats)):
        entropy_document = copy.deepcopy(document)
        entropy_document["settings"]["dwell"]["seed"] = None
        run = run_rust_cli(
            rust_cli, entropy_document, timeout_seconds=rust_timeout_seconds
        )
        run_output = run.get("output") or {}
        run_violations = (
            validity.validate_output(entropy_document, run_output)
            if run.get("ok")
            else []
        )
        entropy.append(
            {
                "ok": run["ok"],
                "seconds": run["seconds"],
                "status": run_output.get("status"),
                "selection": _selection(run_output),
                "search": _search_stats(run_output),
                "violations": [v.as_dict() for v in run_violations],
                "error": run["error"],
            }
        )
    record["entropy_repeats"] = entropy
    selections = {
        tuple(record["rust"]["selection"]),
        *(tuple(run["selection"]) for run in entropy),
    }
    record["distinct_selections_with_entropy"] = len(selections)

    record["raised_budget"] = None
    search = record["rust"]["search"]
    if search.get("budget_bound") and raised_budget_multiplier > 1:
        raised_document = copy.deepcopy(document)
        raised_budget = int(search["node_budget"]) * raised_budget_multiplier
        raised_document["settings"]["node_budget"] = raised_budget
        run = run_rust_cli(
            rust_cli, raised_document, timeout_seconds=rust_timeout_seconds
        )
        run_output = run.get("output") or {}
        run_violations = (
            validity.validate_output(raised_document, run_output)
            if run.get("ok")
            else []
        )
        record["raised_budget"] = {
            "node_budget": raised_budget,
            "multiplier": raised_budget_multiplier,
            "ok": run["ok"],
            "seconds": run["seconds"],
            "status": run_output.get("status"),
            "selection": _selection(run_output),
            "search": _search_stats(run_output),
            "violations": [v.as_dict() for v in run_violations],
            "error": run["error"],
            "selection_matches_best_so_far": (
                _selection(run_output) == record["rust"]["selection"]
                and run_output.get("status") == output.get("status")
            ),
        }
    return record


# ---------------------------------------------------------------------------
# Summary statistics and the budget verdict
# ---------------------------------------------------------------------------


def _percentile(samples: list[float], percentile: float) -> float | None:
    if not samples:
        return None
    ordered = sorted(samples)
    index = max(0, math.ceil(percentile / 100.0 * len(ordered)) - 1)
    return ordered[index]


def _stats(samples: list[float]) -> dict[str, float | int | None]:
    if not samples:
        return {"count": 0, "median": None, "p95": None, "max": None}
    return {
        "count": len(samples),
        "median": statistics.median(samples),
        "p95": _percentile(samples, 95),
        "max": max(samples),
    }


def budget_verdict(records: list[dict[str, Any]]) -> dict[str, Any]:
    """The owner budget rule, applied to measured nodes.

    * p95 nodes < budget: exhaustive search stands.
    * Otherwise, if the budget binds but every budget-bound session's
      raised-budget re-run completed exhaustively with the same selection
      as the best-so-far: raise the budget (to at least the largest
      exhaustive node count observed).
    * Else (raised re-run still bound, selection changed, or no re-run):
      beam fallback design — exhaustive at an affordable budget is not
      proven to reproduce the best-so-far.
    """
    measured = [
        record
        for record in records
        if (record.get("rust") or {}).get("search", {}).get("nodes_visited") is not None
    ]
    if not measured:
        return {
            "code": "inconclusive",
            "explanation": "no Rust search measurements in the corpus (thin or failed data)",
            "p95_nodes": None,
            "budget": None,
            "budget_bound_rate": None,
        }
    nodes = [float(r["rust"]["search"]["nodes_visited"]) for r in measured]
    budgets = [float(r["rust"]["search"]["node_budget"]) for r in measured]
    budget = statistics.median(budgets)
    p95_nodes = _percentile(nodes, 95)
    bound = [r for r in measured if r["rust"]["search"].get("budget_bound")]
    bound_rate = len(bound) / len(measured)
    verdict: dict[str, Any] = {
        "p95_nodes": p95_nodes,
        "budget": budget,
        "budget_bound_sessions": len(bound),
        "budget_bound_rate": bound_rate,
        "measured_sessions": len(measured),
    }
    if p95_nodes is not None and p95_nodes < budget:
        verdict["code"] = "exhaustive_stands"
        verdict["explanation"] = (
            f"p95 nodes {p95_nodes:.0f} < budget {budget:.0f}: exhaustive "
            f"search stands (budget bound on {len(bound)}/{len(measured)} sessions)"
        )
        return verdict
    raised = [r.get("raised_budget") for r in bound]
    if bound and all(
        run
        and run.get("ok")
        and not (run.get("search") or {}).get("budget_bound")
        and run.get("selection_matches_best_so_far")
        for run in raised
    ):
        exhaustive_nodes = [
            float(run["search"]["nodes_visited"]) for run in raised if run
        ]
        verdict["code"] = "raise_budget"
        verdict["recommended_budget_at_least"] = int(max(exhaustive_nodes))
        verdict["explanation"] = (
            f"budget binds on {len(bound)}/{len(measured)} sessions "
            f"({bound_rate:.0%}), but every raised-budget re-run completed "
            "exhaustively with the best-so-far selection unchanged: raise "
            f"the budget to at least {int(max(exhaustive_nodes)):,} nodes"
        )
        return verdict
    verdict["code"] = "beam_fallback_design"
    if not bound:
        detail = "p95 nodes reach the budget without a recorded bound session"
    elif any(not run for run in raised):
        detail = "some budget-bound sessions have no raised-budget re-run"
    elif any((run.get("search") or {}).get("budget_bound") for run in raised if run):
        detail = "a raised-budget re-run still bound, so exhaustive equality is unproven"
    else:
        detail = "a raised-budget re-run changed the selection, so best-so-far is not the exhaustive winner"
    verdict["explanation"] = (
        f"budget binds on {len(bound)}/{len(measured)} sessions and {detail}: "
        "design the beam fallback (or a larger budget with measured cost)"
    )
    return verdict


def summarise(records: list[dict[str, Any]]) -> dict[str, Any]:
    categories = Counter(record.get("category") for record in records)
    buckets: Counter[str] = Counter()
    beyond: list[dict[str, Any]] = []
    for record in records:
        for comparison in record.get("load_comparisons") or []:
            buckets[comparison["bucket"]] += 1
            if comparison["bucket"] == "beyond_5pct":
                beyond.append(
                    {"date": record["date"], "session_type": record["session_type"], **comparison}
                )
    rust_runs = [r for r in records if r.get("rust")]
    entropy_runs = [run for r in records for run in r.get("entropy_repeats") or []]
    return {
        "sessions": len(records),
        "categories": {name: categories.get(name, 0) for name in CATEGORIES},
        "load_buckets": {
            name: buckets.get(name, 0) for name in (*LOAD_BUCKETS, "both_unknown")
        },
        "beyond_5pct_loads": beyond,
        "nodes": _stats(
            [
                float(r["rust"]["search"]["nodes_visited"])
                for r in rust_runs
                if r["rust"].get("search", {}).get("nodes_visited") is not None
            ]
        ),
        "rust_seconds": _stats([float(r["rust"]["seconds"]) for r in rust_runs]),
        "python_seconds": _stats(
            [float(r["python"]["seconds"]) for r in records if r.get("python")]
        ),
        "export_seconds": _stats(
            [
                float(r["export_seconds"])
                for r in records
                if r.get("export_seconds") is not None
                and r.get("category") != "pre_profile"
            ]
        ),
        "budget_bound_rate": (
            sum(1 for r in rust_runs if r["rust"].get("search", {}).get("budget_bound"))
            / len(rust_runs)
            if rust_runs
            else None
        ),
        "entropy": {
            "repeats": len(entropy_runs),
            "invalid": sum(1 for run in entropy_runs if run.get("violations")),
            "sessions_with_multiple_distinct_selections": sum(
                1
                for r in records
                if (r.get("distinct_selections_with_entropy") or 1) > 1
            ),
        },
        "validity_violations": sum(
            len(r["rust"].get("violations") or []) for r in rust_runs
        ),
        "selection_overlap": {
            "rust_entries_compared": sum(
                len(r.get("load_comparisons") or []) for r in records
            ),
            "exercise_also_in_python": sum(
                1
                for r in records
                for c in r.get("load_comparisons") or []
                if c.get("in_python")
            ),
        },
        "raised_budget": {
            "reruns": sum(1 for r in records if r.get("raised_budget")),
            "selection_matched_best_so_far": sum(
                1
                for r in records
                if (r.get("raised_budget") or {}).get(
                    "selection_matches_best_so_far"
                )
            ),
        },
        "budget_verdict": budget_verdict(records),
    }


# ---------------------------------------------------------------------------
# Report rendering
# ---------------------------------------------------------------------------


def _fmt(value: Any, digits: int = 3) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:,.{digits}f}"
    return str(value)


def _stats_line(label: str, stats: dict[str, Any], digits: int = 3) -> str:
    return (
        f"| {label} | {stats['count']} | {_fmt(stats['median'], digits)} | "
        f"{_fmt(stats['p95'], digits)} | {_fmt(stats['max'], digits)} |"
    )


def _side_by_side(record: dict[str, Any]) -> list[str]:
    lines = [
        f"### {record['date']} {record['session_type']} — {record.get('category')}",
        "",
    ]
    if record.get("first_diverging_step"):
        lines += [f"First diverging step: {record['first_diverging_step']}", ""]
    rust_assignment = (record.get("rust") or {}).get("assignment") or []
    python_items = (record.get("python") or {}).get("items") or []
    lines += [
        "| # | Rust slot | Rust exercise | Rust load | Python exercise | Python load | Bucket |",
        "|---|---|---|---:|---|---:|---|",
    ]
    comparisons = {
        (c["slot_id"], c["exercise_id"]): c for c in record.get("load_comparisons") or []
    }
    for position in range(max(len(rust_assignment), len(python_items))):
        rust_entry = rust_assignment[position] if position < len(rust_assignment) else {}
        python_item = python_items[position] if position < len(python_items) else {}
        comparison = comparisons.get(
            (rust_entry.get("slot_id"), rust_entry.get("exercise_id")), {}
        )
        lines.append(
            f"| {position} | {rust_entry.get('slot_id', '—')} | "
            f"{rust_entry.get('exercise_id', '—')} | {_fmt(rust_entry.get('load_kg'), 1)} | "
            f"{python_item.get('exercise_id', '—')} | {_fmt(python_item.get('load_kg'), 1)} | "
            f"{comparison.get('bucket', '—')} |"
        )
    lines.append("")
    return lines


def render_markdown(report: dict[str, Any], *, sample_count: int = 4) -> str:
    summary = report["summary"]
    corpus = report["corpus"]
    verdict = summary["budget_verdict"]
    lines = [
        "# Rust resolver corpus report (issue #80, P3)",
        "",
        f"Generated {report['generated_at']} · seed {report['seed']} · "
        f"entropy repeats {report['entropy_repeats']} · "
        f"raised-budget multiplier ×{report['raised_budget_multiplier']}",
        "",
        "**Real history-derived data when run on the real database: share "
        "with the owner, never commit.** Spinal arithmetic is the scaled "
        "PRG-SPINE-001 set/intensity unit (issue #105); "
        "divergences below carry that unit difference. Non-determinism is "
        "acceptable: the primary run pins the dwell seed, entropy repeats "
        "omit it. Loads are solved at reps-low on the Rust side.",
        "",
        "## Corpus",
        "",
        f"- Requested last {corpus['requested']} actual sessions; found "
        f"{corpus['actual_total']} actual, used {len(corpus['sessions'])}"
        + (
            " (thin history: fewer than requested, used what exists)."
            if len(corpus["sessions"]) < corpus["requested"]
            else "."
        ),
        f"- Excluded from actual: {corpus['excluded'] or 'none'}",
        "- As-of: history, suitability, previous choices, injury/flare "
        "(known-as-of: readings entered after the date do not vote) and "
        "dwell counters (reconstructed from training days before the "
        "date) are as-of each session date; schema v4/v5 has no readiness "
        "field (retired), taper/peak resolve in the exporter and deload "
        "is the Python reducer, so none is a core modifier. "
        "`pre_profile` sessions predate the athlete profile session "
        "target and are excluded from statistics.",
        "",
        "## Summary",
        "",
        "| Category | Sessions |",
        "|---|---:|",
        *[
            f"| {name} | {summary['categories'][name]} |"
            for name in CATEGORIES
        ],
        "",
        "| Load delta bucket | Comparisons |",
        "|---|---:|",
        *[
            f"| {name} | {summary['load_buckets'][name]} |"
            for name in (*LOAD_BUCKETS, "both_unknown")
        ],
        "",
        "| Measure | n | Median | p95 | Max |",
        "|---|---:|---:|---:|---:|",
        _stats_line("Rust nodes visited", summary["nodes"], 0),
        _stats_line("Rust CLI seconds", summary["rust_seconds"]),
        _stats_line("Python build seconds", summary["python_seconds"]),
        _stats_line("Export seconds", summary["export_seconds"]),
        "",
        f"- Budget-bound rate: {_fmt(summary['budget_bound_rate'], 3)}",
        f"- Raised-budget re-runs: {summary['raised_budget']['reruns']}, "
        f"selection matched best-so-far in "
        f"{summary['raised_budget']['selection_matched_best_so_far']}",
        f"- Selection overlap: "
        f"{summary['selection_overlap']['exercise_also_in_python']}/"
        f"{summary['selection_overlap']['rust_entries_compared']} Rust "
        "entries also appear in the Python session (load buckets align "
        "by exercise occurrence, so disjoint selections read as "
        "incomparable)",
        f"- Validity violations (primary runs): {summary['validity_violations']}",
        f"- Entropy: {summary['entropy']['repeats']} repeats, "
        f"{summary['entropy']['invalid']} invalid, "
        f"{summary['entropy']['sessions_with_multiple_distinct_selections']} "
        "sessions with more than one distinct selection across seed+entropy",
        "",
        "## Budget verdict",
        "",
        f"**{verdict['code']}** — {verdict['explanation']}",
        "",
        "Rule: p95 nodes < budget ⇒ exhaustive stands; budget binds but "
        "best-so-far equals the exhaustive winner on raised-budget re-run "
        "⇒ raise the budget; otherwise beam fallback design.",
        "",
    ]
    if summary["beyond_5pct_loads"]:
        lines += [
            "## Loads beyond 5% (with modifier reasons)",
            "",
            "| Date | Type | Slot | Exercise | Rust kg | Python kg | Δ% | Rust modifiers | Python basis/factor |",
            "|---|---|---|---|---:|---:|---:|---|---|",
        ]
        for row in summary["beyond_5pct_loads"]:
            lines.append(
                f"| {row['date']} | {row['session_type']} | {row['slot_id']} | "
                f"{row['exercise_id']} | {_fmt(row['rust_load_kg'], 1)} | "
                f"{_fmt(row['python_load_kg'], 1)} | {_fmt(row['delta_pct'], 1)} | "
                f"{', '.join(row['rust_modifier_reasons']) or 'none'} | "
                f"{row['python_load_basis']} / {_fmt(row['python_load_factor'])} |"
            )
        lines.append("")
    infeasible = [
        record for record in report["sessions"]
        if (record.get("rust") or {}).get("status") == "infeasible"
    ]
    if infeasible:
        lines += ["## Infeasible sessions: exclusion reasons", ""]
        for record in infeasible:
            rust = record.get("rust") or {}
            infeasibility = rust.get("infeasibility") or {}
            lines += [
                f"### {record['date']} {record['session_type']} — "
                f"{infeasibility.get('constraint')} "
                f"({infeasibility.get('slot_id')}): "
                f"{infeasibility.get('detail')}",
                "",
                "| Slot | Exercise | Reason | Detail |",
                "|---|---|---|---|",
            ]
            for exclusion in rust.get("exclusions") or []:
                lines.append(
                    f"| {exclusion.get('slot_id')} | "
                    f"{exclusion.get('exercise_id')} | "
                    f"{exclusion.get('reason')} | "
                    f"{exclusion.get('detail') or '—'} |"
                )
            lines.append("")
    lines += [
        "## Per-session",
        "",
        "| Date | Type | Gap d | Category | Nodes | Bound | Rust s | Python s | Distinct (entropy) | Raised match |",
        "|---|---|---:|---|---:|---|---:|---:|---:|---|",
    ]
    for record in report["sessions"]:
        search = (record.get("rust") or {}).get("search") or {}
        raised = record.get("raised_budget") or {}
        lines.append(
            f"| {record['date']} | {record['session_type']} | "
            f"{_fmt(record.get('gap_days_from_previous_actual'), 0)} | "
            f"{record.get('category')} | {_fmt(search.get('nodes_visited'), 0)} | "
            f"{'yes' if search.get('budget_bound') else 'no'} | "
            f"{_fmt((record.get('rust') or {}).get('seconds'))} | "
            f"{_fmt((record.get('python') or {}).get('seconds'))} | "
            f"{record.get('distinct_selections_with_entropy', '—')} | "
            f"{raised.get('selection_matches_best_so_far', '—')} |"
        )
    lines.append("")
    samples: list[dict[str, Any]] = []
    for wanted in ("different_valid", "identical", "rust_infeasible_python_ok",
                   "python_failed_rust_ok", "rust_invalid", "both_failed"):
        for record in report["sessions"]:
            if record.get("category") == wanted and record not in samples:
                samples.append(record)
                break
    samples = samples[:sample_count] if sample_count > 0 else []
    if samples:
        lines += ["## Side-by-side samples", ""]
        for record in samples:
            lines += _side_by_side(record)
    lines += [
        "## Reading this report",
        "",
        "- `identical`: same exercises in order, same sets/reps/RIR, loads "
        "exact (or both unknown). `different_valid`: Rust output passed "
        "the independent validity checker but diverges from Python — data "
        "for owner judgement, not a failure by default.",
        "- `rust_invalid` is a stop sign: the checker found a hard-rule "
        "breach (pool, eligibility, dwell cap, choose-one, spinal, "
        "required patterns, load/top-set/warm-up consistency).",
        "- `rust_infeasible_python_ok` / `python_failed_rust_ok` / "
        "`both_failed` name which side could not produce a session as-of; "
        "infeasible sessions list per-candidate exclusion reasons above.",
        "- `pre_profile`: no athlete-profile session target existed "
        "as-of that date; excluded from statistics, not a failure.",
        "- Load buckets align by exercise occurrence; beyond-5% rows list "
        "the Rust modifier reasons and the Python load basis/factor.",
        "",
    ]
    return "\n".join(lines)


def run_corpus(
    conn: sqlite3.Connection,
    *,
    sessions: int = 36,
    seed: int = 42,
    entropy_repeats: int = 3,
    rust_cli: Path,
    node_budget: int | None = None,
    raised_budget_multiplier: int = 25,
    rust_timeout_seconds: float = 180.0,
) -> dict[str, Any]:
    corpus = select_sessions(conn, sessions)
    records = [
        run_session(
            conn,
            session,
            rust_cli=rust_cli,
            seed=seed,
            entropy_repeats=entropy_repeats,
            node_budget=node_budget,
            raised_budget_multiplier=raised_budget_multiplier,
            rust_timeout_seconds=rust_timeout_seconds,
        )
        for session in corpus["sessions"]
    ]
    return {
        "generated_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "seed": seed,
        "entropy_repeats": entropy_repeats,
        "raised_budget_multiplier": raised_budget_multiplier,
        "node_budget_override": node_budget,
        "corpus": corpus,
        "sessions": records,
        "summary": summarise(records),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True, type=Path, help="SQLite database (read-only)")
    parser.add_argument(
        "--sessions", type=int, default=36, help="last N actual sessions (default 36)"
    )
    parser.add_argument("--seed", type=int, default=42, help="fixed dwell seed for the primary run")
    parser.add_argument(
        "--entropy-repeats",
        type=int,
        default=3,
        help="extra Rust runs per session with the seed omitted (default 3)",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("rust-corpus-report"),
        help="report directory (Markdown + JSON); keep outside the repo for real data",
    )
    parser.add_argument(
        "--rust-cli",
        type=Path,
        default=ROOT / "rust" / "target" / "release" / "resolver-cli",
        help="resolver-cli binary (release build)",
    )
    parser.add_argument(
        "--node-budget",
        type=int,
        default=None,
        help="override settings.node_budget in every exported document",
    )
    parser.add_argument(
        "--raised-budget-multiplier",
        type=int,
        default=25,
        help="budget multiplier for the raised-budget re-run of bound sessions",
    )
    parser.add_argument(
        "--rust-timeout-seconds", type=float, default=180.0, help="per Rust CLI run timeout"
    )
    parser.add_argument(
        "--sample-count", type=int, default=4, help="side-by-side samples in the report"
    )
    args = parser.parse_args(argv)

    if not args.db.exists():
        parser.error(f"database not found: {args.db}")
    if not args.rust_cli.exists():
        parser.error(
            f"rust CLI not found: {args.rust_cli} "
            "(build: cargo build --manifest-path rust/Cargo.toml --release "
            "--locked -p resolver-cli)"
        )
    conn = open_read_only(args.db)
    try:
        report = run_corpus(
            conn,
            sessions=args.sessions,
            seed=args.seed,
            entropy_repeats=args.entropy_repeats,
            rust_cli=args.rust_cli,
            node_budget=args.node_budget,
            raised_budget_multiplier=args.raised_budget_multiplier,
            rust_timeout_seconds=args.rust_timeout_seconds,
        )
    finally:
        conn.close()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / "report.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )
    (args.out_dir / "report.md").write_text(
        render_markdown(report, sample_count=args.sample_count), encoding="utf-8"
    )
    summary = report["summary"]
    print(
        f"corpus: {len(report['sessions'])} sessions "
        f"(requested {args.sessions}, actual {report['corpus']['actual_total']})"
    )
    print(f"categories: {summary['categories']}")
    print(f"budget verdict: {summary['budget_verdict']['code']} — "
          f"{summary['budget_verdict']['explanation']}")
    print(f"report: {args.out_dir / 'report.md'} and {args.out_dir / 'report.json'}")
    try:
        args.out_dir.resolve().relative_to(ROOT)
    except ValueError:
        pass
    else:
        print(
            "WARNING: --out-dir is inside the repo; a real-data report must "
            "never be committed. Move it out or delete it after sharing."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

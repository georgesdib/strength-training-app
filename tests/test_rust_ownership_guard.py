"""Guard tests for Rust-path ownership (issue #157, plan #158 step 0): synthetic data only.

With `rust_resolver.enabled` on, Python must not prescribe a workout and must not change one
the Rust core prescribed. Two kinds of test pin that:

* D1, guard: the Python decision functions of one #157 item are replaced with functions that
  record the call and raise, then a web, phone-worker or CLI operation runs.
* D2, pass-through: every prescribed value in the saved plan equals the core output.

Today's failures are `xfail(strict=True)` and name their #157 item, so a fix that lands
without removing its mark fails CI. Each mark accepts only `PythonDecided`, so a test that
breaks for any other reason still fails.

A new path or item goes into `PATHS` / `GUARDS`; `test_every_guard_has_a_target` and the
xfail table keep the matrix honest.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import sys
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from test_rust_corpus import build_synthetic_store
from test_rust_prescriber import FOR_DATE, RUST_CLI, _anchor_due_deload, _enable, requires_cli

from strength_coach import cli, workout
from strength_coach.features.deload import DeloadContext
from strength_coach.prescribe import (
    build_prescription,
    catalogue,
    constraints,
    engine,
    minimum_session,
    rust_export,
    rust_prescriber,
    rust_validity,
    schedule,
    warmup,
)
from strength_coach.prescribe.resolver import ResolverBuildError
from strength_coach.store import db, ios_devices, ios_workflow, repositories
from strength_coach.web import ios_plan_worker, plan_amendments
from strength_coach.web.server import Handler, prescription_dict

pytestmark = requires_cli

NOW = dt.datetime(2026, 9, 7, 8, 0, tzinfo=dt.UTC)
SESSION = "bench_squat"


class PythonDecided(AssertionError):
    """Python decided or changed something the Rust core owns."""


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


def _add_velocity(conn: sqlite3.Connection) -> None:
    """Give every synthetic set a velocity, so calibrations produce VBT targets.

    `clean_set` is append-only; the triggers are lifted around this one fixture update.
    """
    triggers = conn.execute(
        "SELECT name, sql FROM sqlite_master "
        "WHERE type = 'trigger' AND tbl_name = 'clean_set'"
    ).fetchall()
    for trigger in triggers:
        conn.execute(f"DROP TRIGGER {trigger[0]}")
    conn.execute(
        "UPDATE clean_set SET velocity_mps = 0.30 + 0.05 * rir + 0.002 * (set_id % 5), "
        "velocity_present = 1"
    )
    for trigger in triggers:
        conn.execute(trigger[1])


@pytest.fixture(scope="module")
def template_db(tmp_path_factory) -> Path:
    """One synthetic store with the Rust resolver on and a paired phone."""
    path = tmp_path_factory.mktemp("ownership") / "template.db"
    store = build_synthetic_store(str(path), sessions=36)
    conn = store.connection
    _add_velocity(conn)
    # Top set preferred, so swaps and trims meet a structured main lift.
    _enable(conn, RUST_CLI, **{"resolver.top_set.mode": "preferred"})
    code = ios_devices.mint_pairing_code(conn)["code"]
    ios_devices.pair(conn, code=code, label="iPhone")
    conn.commit()
    store.close()
    return path


@dataclass
class World:
    """One test's private copy of the store."""

    path: Path
    conn: sqlite3.Connection


@pytest.fixture
def world(template_db, tmp_path, monkeypatch) -> Iterator[World]:
    """A throwaway copy of the template store, with the clock pinned to the plan date."""
    path = tmp_path / "coach.db"
    source = sqlite3.connect(template_db)
    target = sqlite3.connect(path)
    source.backup(target)
    source.close()
    target.close()
    monkeypatch.setattr(ios_workflow, "now", lambda: NOW)
    monkeypatch.setattr(ios_workflow, "now_iso", lambda: ios_workflow.iso(NOW))
    from strength_coach import plan_validity

    monkeypatch.setattr(plan_validity, "london_today", lambda: NOW.date())
    schedule_cache = getattr(schedule, "_SCHEDULE_CACHE", None)
    if schedule_cache is not None:
        schedule_cache.clear()
    store = db.Store(str(path))
    yield World(path, store.connection)
    store.close()


def _block_main_lifts(conn: sqlite3.Connection) -> None:
    """Rate every main-lift candidate as not doable, so no main session can be scheduled."""
    mains: set[str] = set()
    for session_type in ("squat", "hinge", "bench_squat", "bench_hinge"):
        document = rust_export.build_document(
            conn, for_date=FOR_DATE, session_type=session_type, seed=42
        )
        for slot in document["slots"]:
            if slot.get("essential"):
                mains.update(c["exercise_id"] for c in slot["candidates"])
    for exercise_id in sorted(mains):
        repositories.append_exercise_suitability(
            conn, exercise_id=exercise_id, rated_on="2026-09-01",
            can_do=False, will_do=False, feels_bad=False,
        )
    conn.commit()


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------


def _web_generate(world: World, **body: Any) -> dict[str, Any]:
    """The web Prescribe action."""
    return Handler._prescribe(
        world.conn, {"date": FOR_DATE, "session_type": SESSION, **body}
    )


def _worker_build(
    world: World,
    *,
    requested: str = SESSION,
    settings: Mapping[str, Any] | None = None,
    inputs: Mapping[str, Any] | None = None,
) -> tuple[str, str, str | None]:
    """The phone plan worker building one queued request; returns id, plan and catalogue."""
    conn = world.conn
    issued_plan_id = str(uuid.uuid4())
    pairing = ios_workflow.primary_phone_pairing(conn)
    assert pairing is not None
    ios_workflow.enqueue_plan_request(
        conn,
        issued_plan_id=issued_plan_id,
        execution_id=str(uuid.uuid4()),
        device_id=pairing,
        pairing_device_id=pairing,
        for_date=FOR_DATE,
        requested_session_type=requested,
        settings={"session_type": requested, **(settings or {})},
        build_inputs=dict(inputs or {}),
        readiness_json="{}",
        created_at=ios_workflow.now_iso(),
        request_expires_at="2026-09-08T08:00:00+00:00",
    )
    row = conn.execute(
        "SELECT * FROM ios_issued_plan WHERE issued_plan_id = ?", (issued_plan_id,)
    ).fetchone()
    plan_json, _session_type, load_catalogue = ios_plan_worker.build_plan(conn, row)
    return issued_plan_id, plan_json, load_catalogue


def _worker_generate(world: World, **request: Any) -> dict[str, Any]:
    """The plan the phone worker would save for one request."""
    return json.loads(_worker_build(world, **request)[1])


def _cli_generate(world: World, session_type: str = SESSION) -> dict[str, Any]:
    """`strength-coach run`; returns nothing beyond the exit status."""
    status = cli.main([
        "--db", str(world.path), "run", "--date", FOR_DATE,
        "--session-type", session_type, "--deload", "no",
    ])
    assert status == 0, f"strength-coach run exited {status}"
    return {}


def _published(world: World) -> tuple[str, dict[str, Any]]:
    """A live web-built plan to amend or to start a workout from."""
    _web_generate(world)
    row = world.conn.execute(
        "SELECT issued_plan_id, plan_json FROM ios_issued_plan "
        "WHERE superseded_at IS NULL ORDER BY created_at DESC LIMIT 1"
    ).fetchone()
    assert row is not None, "the web build did not publish a plan"
    return str(row["issued_plan_id"]), json.loads(row["plan_json"])


def _amend(world: World, issued_plan_id: str, operation: dict[str, Any]) -> dict[str, Any]:
    """Apply one web amendment and return the replacement plan as saved."""
    issued = plan_amendments.amend_plan(
        world.conn, {"issued_plan_id": issued_plan_id, "items": [operation]}
    )
    row = world.conn.execute(
        "SELECT plan_json FROM ios_issued_plan WHERE issued_plan_id = ?",
        (issued["issued_plan_id"],),
    ).fetchone()
    return json.loads(row["plan_json"])


def _main_item(plan: Mapping[str, Any]) -> dict[str, Any]:
    """The first essential loaded item, which is the slot a swap or edit targets."""
    return next(i for i in plan["items"] if i["essential"] and i.get("load_kg"))


def _replacement_for(plan: Mapping[str, Any]) -> str:
    """A main lift with synthetic history that is not already in the plan."""
    used = {item["exercise_id"] for item in plan["items"]}
    return next(
        e for e in ("bench_press", "competition_squat", "bench_press_pause")
        if e not in used
    )


def _identity(item: Mapping[str, Any]) -> int:
    return int(item["order_index"])


def _web_swap(world: World) -> Callable[[], dict[str, Any]]:
    issued_plan_id, plan = _published(world)
    target = _main_item(plan)
    operation = {
        "op": "substitute", "plan_item_index": _identity(target),
        "exercise_id": _replacement_for(plan),
    }
    return lambda: _amend(world, issued_plan_id, operation)


def _web_add(world: World) -> Callable[[], dict[str, Any]]:
    issued_plan_id, plan = _published(world)
    operation = {
        "op": "add", "after_plan_item_index": _identity(plan["items"][-1]),
        "exercise_id": _replacement_for(plan), "sets": 2, "reps_low": 5,
        "reps_high": 5, "rir_target": 2,
    }
    return lambda: _amend(world, issued_plan_id, operation)


def _web_edit(world: World) -> Callable[[], dict[str, Any]]:
    """The athlete types a new load for the main lift."""
    issued_plan_id, plan = _published(world)
    target = _main_item(plan)
    operation: dict[str, Any] = {"op": "edit", "plan_item_index": _identity(target)}
    if target["set_groups"]:
        operation["set_groups"] = [
            {key: value for key, value in group.items()
             if key in ("sets", "reps_low", "reps_high", "rir_target")}
            | {"load_kg": group["load_kg"] - 5}
            for group in target["set_groups"]
        ]
    else:
        operation["load_kg"] = target["load_kg"] - 5
    return lambda: _amend(world, issued_plan_id, operation)


def _phone_change(world: World, kind: str) -> Callable[[], dict[str, Any]]:
    """A swap or addition logged on the phone that the server has to solve."""
    _issued_plan_id, plan = _published(world)
    started = workout.start(world.conn, for_date=FOR_DATE, plan=plan, session_type=SESSION)
    if kind == "substitution":
        target = _main_item(plan)
        arguments: dict[str, Any] = {"plan_item_index": _identity(target)}
    else:
        arguments = {
            "after_item_index": _identity(plan["items"][-1]),
            "reps_low": 5, "reps_high": 5, "rir_target": 2,
        }

    def run() -> dict[str, Any]:
        return workout.record_execution_change(
            world.conn, started["workout_id"], client_event_id=str(uuid.uuid4()),
            kind=kind, exercise_id=_replacement_for(plan), **arguments,
        )

    return run


def _later(
    operation: Callable[..., dict[str, Any]], **kwargs: Any
) -> Callable[[World], Callable[[], dict[str, Any]]]:
    """Wrap a build that needs no prior state."""
    return lambda world: lambda: operation(world, **kwargs)


def _no_main_lift(
    operation: Callable[..., dict[str, Any]], **kwargs: Any
) -> Callable[[World], Callable[[], dict[str, Any]]]:
    """Wrap a build on a day when no main lift is eligible."""

    def setup(world: World) -> Callable[[], dict[str, Any]]:
        _block_main_lifts(world.conn)
        return lambda: operation(world, **kwargs)

    return setup


# Each entry is setup(world) -> the operation under test. Setup runs before the guards go in.
PATHS: dict[str, Callable[[World], Callable[[], dict[str, Any]]]] = {
    "web": _later(_web_generate),
    "web_auto": _later(_web_generate, session_type="auto"),
    "web_accessory": _later(_web_generate, session_type="accessory"),
    "web_recovery": _later(_web_generate, illness_recovery=True),
    "web_no_main": _no_main_lift(_web_generate, session_type="auto"),
    "worker": _later(_worker_generate),
    "worker_auto": _later(_worker_generate, requested="auto"),
    "worker_accessory": _later(_worker_generate, requested="accessory"),
    "worker_recovery": _later(_worker_generate, inputs={"illness_recovery": True}),
    "worker_no_main": _no_main_lift(_worker_generate, requested="auto"),
    "cli": _later(_cli_generate),
    "cli_auto": _later(_cli_generate, session_type="auto"),
    "cli_accessory": _later(_cli_generate, session_type="accessory"),
    "cli_no_main": _no_main_lift(_cli_generate, session_type="auto"),
    "web_swap": _web_swap,
    "web_add": _web_add,
    "web_edit": _web_edit,
    "phone_swap": lambda world: _phone_change(world, "substitution"),
    "phone_add": lambda world: _phone_change(world, "addition"),
}


# ---------------------------------------------------------------------------
# D1: guard
# ---------------------------------------------------------------------------


# #157 item -> the Python functions that make that decision today. A fix keeps them for the
# flag-off path and stops calling them flag-on.
GUARDS: dict[str, tuple[tuple[Any, str], ...]] = {
    "A1-flare-policy": ((engine, "_resolve_flare_policy"),),
    "A2-set-groups": ((catalogue, "shape_from_base"),),
    "A3-warmups": ((warmup, "for_item"), (warmup, "attach")),
    # The same builder run for a generated item, which the core values then overwrite.
    "C3-builder-warmups": ((warmup, "for_item"), (warmup, "attach")),
    "A4-top-set-resize": ((engine, "_resize_top_set_groups"),),
    "B1-accessory-shape": ((minimum_session, "build_resolver_shape"),),
    "B2-next-session": ((schedule, "next_session_type"),),
    "B3-accessory-fallback": ((minimum_session, "fallback_target_minutes"),),
    "B5-volume-drop": ((engine, "_drop_branch_applies"),),
    "C1-vbt-choice": ((engine, "_lowest_resolved_target"), (engine, "_rep_targets")),
    "C2-verdict": (
        (engine, "_constraint_report"),
        (engine, "validate_prescription"),
        (constraints, "evaluate"),
    ),
    "C3-item-builder": (
        (engine, "build_item_from_store"),
        (engine, "_resolve_item_load"),
    ),
    "C4-figures": (
        (minimum_session, "estimate_minutes"),
        (engine, "_set_weighted_intensity"),
    ),
}

# A swap, addition or edit changes a plan the core already prescribed; the rest build one.
CHANGE_PATHS = ("web_swap", "web_add", "web_edit", "phone_swap", "phone_add")
BUILD_PATHS = tuple(path for path in PATHS if path not in CHANGE_PATHS)

# Items whose functions are shared with another item are only checked on their own paths:
# the flare policy and warm-up builders also run inside the Python item builder (C3).
ITEM_PATHS: dict[str, tuple[str, ...]] = {
    "A1-flare-policy": CHANGE_PATHS,
    "A3-warmups": CHANGE_PATHS,
    "C3-builder-warmups": BUILD_PATHS,
}

# (item, path) pairs that fail today. Delete a row in the same change that fixes it.
KNOWN_FAILURES: dict[str, tuple[str, ...]] = {
    "C3-builder-warmups": BUILD_PATHS,
    "B1-accessory-shape": (
        "web_accessory", "web_no_main", "worker_accessory", "worker_no_main",
        "cli_accessory", "cli_no_main",
    ),
    "B2-next-session": (
        "web_auto", "web_no_main", "worker_auto", "worker_no_main", "cli_auto",
        "cli_no_main",
    ),
    "B3-accessory-fallback": ("web_no_main", "worker_no_main", "cli_no_main"),
    "B5-volume-drop": BUILD_PATHS,
    "C1-vbt-choice": (
        "web", "web_auto", "web_accessory", "web_recovery", "web_no_main", "worker",
        "worker_auto", "worker_accessory", "worker_recovery", "worker_no_main", "cli",
        "cli_auto", "cli_accessory", "cli_no_main", "web_swap", "web_add", "phone_swap",
        "phone_add",
    ),
    "C2-verdict": (
        "web", "web_auto", "web_accessory", "web_recovery", "web_no_main", "worker",
        "worker_auto", "worker_accessory", "worker_recovery", "worker_no_main", "cli",
        "cli_auto", "cli_accessory", "cli_no_main", "web_swap", "web_add", "web_edit",
    ),
    "C3-item-builder": BUILD_PATHS,
    "C4-figures": (
        "web", "web_auto", "web_accessory", "web_recovery", "web_no_main", "worker",
        "worker_auto", "worker_accessory", "worker_recovery", "worker_no_main", "cli",
        "cli_auto", "cli_accessory", "cli_no_main", "web_swap", "web_add", "web_edit",
    ),
}


def _params(items: Sequence[str]) -> list[Any]:
    return [
        pytest.param(
            item, path, id=f"{item}-{path}",
            marks=_xfail(item) if path in KNOWN_FAILURES.get(item, ()) else (),
        )
        for item in items
        for path in ITEM_PATHS.get(item, tuple(PATHS))
    ]


def _xfail(item: str) -> pytest.MarkDecorator:
    """Today's failure of one #157 item; strict, so a fix must delete the mark."""
    return pytest.mark.xfail(strict=True, raises=PythonDecided, reason=f"#157 {item}")


def test_every_guard_has_a_target():
    """A renamed function must not turn its guard into a no-op."""
    for item, targets in GUARDS.items():
        for module, name in targets:
            assert callable(getattr(module, name)), f"{item}: {module.__name__}.{name}"


@pytest.mark.parametrize(("item", "path"), _params(tuple(GUARDS)))
def test_python_does_not_decide(world, monkeypatch, item, path):
    run = PATHS[path](world)
    calls: list[str] = []

    def guard(name: str) -> Callable[..., Any]:
        def refuse(*_args: Any, **_kwargs: Any) -> Any:
            caller = sys._getframe(1)
            calls.append(f"{name} <- {caller.f_code.co_name}:{caller.f_lineno}")
            raise PythonDecided(name)

        return refuse

    engine.clear_prescription_cache()
    for module, name in GUARDS[item]:
        monkeypatch.setattr(module, name, guard(f"{module.__name__}.{name}"))
    # An adapter may catch the guard's exception and report its own, so the record of the
    # call is what decides. Any other failure is a real one and is re-raised.
    try:
        run()
    except Exception:
        if not calls:
            raise
    if calls:
        raise PythonDecided(f"{item} on {path}: {sorted(set(calls))}")


# ---------------------------------------------------------------------------
# D1: decisions that have no single function to guard
# ---------------------------------------------------------------------------


def _record_core(monkeypatch) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Record every resolve-mode (document, output) pair exchanged with the core."""
    calls: list[tuple[dict[str, Any], dict[str, Any]]] = []
    real = rust_prescriber.run_rust_cli

    def record(cli_path, timeout_seconds, document):
        output = real(cli_path, timeout_seconds, document)
        calls.append((dict(document), output))
        return output

    monkeypatch.setattr(rust_prescriber, "run_rust_cli", record)
    return calls


def _deload_plan(world: World, *, confirmed: bool = True) -> Any:
    """Build on a due deload week, with or without the athlete's confirmation."""
    _anchor_due_deload(world.conn)
    world.conn.commit()
    engine.clear_prescription_cache()
    return build_prescription(
        world.conn,
        for_date=FOR_DATE,
        session_type=SESSION,
        deload_context=DeloadContext(
            presentation="cli_confirmed" if confirmed else "cli_unconfirmed"
        ),
        request_load_catalogue=True,
    )


@pytest.mark.parametrize("path", ["web_swap", "web_add", "phone_swap", "phone_add"])
def test_change_during_a_deload_keeps_the_deload(world, monkeypatch, path):
    """A1: the core is told about the plan's deload when it solves a swap or addition."""
    plan = prescription_dict(_deload_plan(world))
    assert plan["notes"]["deload"]["load_multiplier"] < 1
    issued = plan_amendments.publish_web_plan(
        world.conn, plan, requested_session_type=SESSION
    )
    assert issued is not None
    saved = json.loads(world.conn.execute(
        "SELECT plan_json FROM ios_issued_plan WHERE issued_plan_id = ?",
        (issued["issued_plan_id"],),
    ).fetchone()["plan_json"])
    # The change paths start from whatever is live, which is this deload plan.
    monkeypatch.setattr(
        sys.modules[__name__], "_published",
        lambda _world: (issued["issued_plan_id"], saved),
    )
    run = PATHS[path](world)
    calls = _record_core(monkeypatch)
    run()
    assert calls, f"{path} did not ask the core"
    entry = calls[-1][1]["assignment"][-1]
    if not entry["load_reduction"]["deload_applied"]:
        raise PythonDecided(f"{path}: solved with no deload")


def test_swap_of_the_same_lift_in_a_deload_returns_the_planned_load(world):
    """A1 parity: the change path reduces load exactly as generation did, and only once."""
    plan = prescription_dict(_deload_plan(world))
    item = next(i for i in plan["items"] if i["essential"] and i.get("load_kg"))
    solved, _warnings, _vbt = engine.resolve_replacement(
        world.conn, for_date=FOR_DATE, session_type=SESSION,
        exercise_id=item["exercise_id"], sets=item["sets"], reps_low=item["reps_low"],
        reps_high=item["reps_high"], rir_target=item["rir_target"], rest_s=item["rest_s"],
        essential=item["essential"], order_index=item["order_index"], plan=plan,
    )
    assert (solved.load_kg, solved.sets, solved.rir_target) == (
        item["load_kg"], item["sets"], item["rir_target"]
    )


def test_offline_checker_accepts_a_frozen_decision(world, monkeypatch):
    """A1: the independent checker restates the load-only reduction of a changed item."""
    plan = prescription_dict(_deload_plan(world))
    decision = rust_prescriber.plan_deload_decision(plan)
    assert decision
    calls = _record_core(monkeypatch)
    item = next(i for i in plan["items"] if i["essential"] and i.get("load_kg"))
    engine.resolve_replacement(
        world.conn, for_date=FOR_DATE, session_type=SESSION,
        exercise_id=item["exercise_id"], sets=item["sets"], reps_low=item["reps_low"],
        reps_high=item["reps_high"], rir_target=item["rir_target"], rest_s=item["rest_s"],
        essential=item["essential"], order_index=item["order_index"], plan=plan,
    )
    document, output = calls[-1]
    assert document["deload"]["frozen_decision"] == decision
    assert rust_validity.validate_output(document, output) == []


def test_change_to_a_deload_plan_without_a_stored_decision_is_refused(world):
    """A1: a deload the core cannot be told about stops the change, never a full load."""
    plan = prescription_dict(_deload_plan(world))
    del plan["generated_session"]
    with pytest.raises(ResolverBuildError, match="generate the plan again"):
        rust_prescriber.plan_deload_decision(plan)


def test_swap_to_a_lift_with_no_history_keeps_the_unknown_load(world):
    """A2: an unknown replacement load drops the groups and says why (plan #158 step 2)."""
    issued_plan_id, plan = _published(world)
    target = next(item for item in plan["items"] if item["set_groups"])
    swapped = _amend(world, issued_plan_id, {
        "op": "substitute", "plan_item_index": _identity(target),
        "exercise_id": "ssb_squat",
    })
    item = next(i for i in swapped["items"] if i["exercise_id"] == "ssb_squat")
    assert item["load_kg"] is None and item["set_groups"] == []
    assert "no_e1rm_basis" in item["unknown_load_reason"]


def test_swap_of_a_top_set_lift_for_itself_keeps_its_groups(world):
    """A2 parity: the core's group loads equal the ones generation prescribed."""
    plan = _web_generate(world)
    item = next(i for i in plan["items"] if i["set_groups"])
    solved, _warnings, _vbt = engine.resolve_replacement(
        world.conn, for_date=FOR_DATE, session_type=SESSION,
        exercise_id=item["exercise_id"], sets=item["sets"], reps_low=item["reps_low"],
        reps_high=item["reps_high"], rir_target=item["rir_target"], rest_s=item["rest_s"],
        essential=item["essential"], order_index=item["order_index"], plan=plan,
        groups=item["set_groups"],
    )
    # Whatever RIR the core's modifiers add to the slot (a return-to-training raise here)
    # applies to every group, as it does to a straight-set swap.
    added = solved.rir_target - item["rir_target"]
    assert added >= 0
    assert [(g.sets, g.reps_low, g.rir_target) for g in solved.set_groups] == [
        (g["sets"], g["reps_low"], g["rir_target"] + added) for g in item["set_groups"]
    ]
    assert solved.load_kg == solved.set_groups[-1].load_kg


def test_edited_load_gets_core_warmups_without_altering_the_edit(world):
    """A3: the athlete's own load stands; the core rebuilds the ramp under it."""
    issued_plan_id, plan = _published(world)
    target = next(
        item for item in plan["items"]
        if item["essential"] and item["load_kg"] and not item["set_groups"]
    )
    edited = _amend(world, issued_plan_id, {
        "op": "edit", "plan_item_index": _identity(target), "load_kg": 100.0,
    })
    item = next(i for i in edited["items"] if _identity(i) == _identity(target))
    assert item["load_kg"] == 100.0
    loads = [rung["load_kg"] for rung in item["warmup"]]
    assert loads and loads == sorted(loads) and loads[-1] < 100.0


def test_offline_catalogue_keeps_the_deload(world):
    """A1: the phone's substitution table is reduced on a deload plan."""
    deload = _deload_plan(world)
    full = _deload_plan(world, confirmed=False)
    assert deload.load_catalogue and full.load_catalogue
    if deload.load_catalogue["exercises"] == full.load_catalogue["exercises"]:
        raise PythonDecided("the deload catalogue equals the full-load catalogue")


def test_web_plan_does_not_reuse_a_catalogue_across_deload_states(world):
    """A1: a web-built deload plan must not carry an earlier full-load catalogue."""
    issued_plan_id, plan_json, earlier = _worker_build(world)
    assert earlier
    world.conn.execute(
        "UPDATE ios_issued_plan SET status = 'building' WHERE issued_plan_id = ?",
        (issued_plan_id,),
    )
    assert ios_workflow.publish_plan(
        world.conn, issued_plan_id=issued_plan_id, plan_json=plan_json,
        resolved_session_type=SESSION, ready_at=ios_workflow.now_iso(),
        plan_expires_at="2026-09-08T08:00:00+00:00", load_catalogue_json=earlier,
    ) == 1
    world.conn.commit()
    issued = plan_amendments.publish_web_plan(
        world.conn, prescription_dict(_deload_plan(world)), requested_session_type=SESSION
    )
    assert issued is not None
    reused = world.conn.execute(
        "SELECT load_catalogue_json FROM ios_issued_plan WHERE issued_plan_id = ?",
        (issued["issued_plan_id"],),
    ).fetchone()["load_catalogue_json"]
    if reused == earlier:
        raise PythonDecided("reused the catalogue of a plan with no deload")


@_xfail("B4")
@pytest.mark.parametrize("path", ["web_recovery", "worker_recovery"])
def test_illness_recovery_shape_is_left_to_the_core(world, monkeypatch, path):
    """B4: the adapter states the athlete's choice and does not turn it into a shape."""
    run = PATHS[path](world)
    requests: list[dict[str, Any]] = []
    real = rust_prescriber.export_document

    def record(*args, **kwargs):
        requests.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(rust_prescriber, "export_document", record)
    run()
    assert requests, f"{path} did not build through the core"
    if requests[0].get("minimum_session") or requests[0].get("top_set_intent") == "off":
        raise PythonDecided(f"{path}: Python chose the recovery shape")


@_xfail("C1")
def test_velocity_exclusion_is_not_a_python_list(world, monkeypatch):
    """C1: which lifts get no target is the core's answer, from config."""
    plan = _web_generate(world)
    targeted = {i["exercise_id"] for i in plan["items"] if i["vbt"]}
    assert targeted, "the fixture produced no velocity target"
    monkeypatch.setattr(engine, "VBT_UNRELIABLE", targeted)
    engine.clear_prescription_cache()
    again = _web_generate(world)
    if {i["exercise_id"] for i in again["items"] if i["vbt"]} != targeted:
        raise PythonDecided("engine.VBT_UNRELIABLE removed a target")


# ---------------------------------------------------------------------------
# D2: pass-through
# ---------------------------------------------------------------------------


def _core_values(entry: Mapping[str, Any]) -> dict[str, Any]:
    """The prescribed values of one core assignment, in plan-item terms."""
    top = entry.get("top_set") or {}
    groups = (
        [top["top_set"], *(top.get("back_offs") or [])]
        if top.get("status") == "applied" and top.get("top_set") else []
    )
    # A structured item's summary load and RIR are the back-off group's.
    rir = entry.get("effective_rir")
    summary = groups[-1] if groups else {
        "load_kg": entry.get("load_kg"),
        "rir": entry.get("rir_low") if rir is None else rir,
    }
    return {
        "sets": entry["sets"],
        "reps_low": entry["reps_low"],
        "reps_high": entry["reps_high"],
        "load_kg": summary["load_kg"],
        "rir_target": summary["rir"],
        "set_groups": [
            (g["sets"], g["load_kg"], g["reps_low"], g["reps_high"], g["rir"]) for g in groups
        ],
        "warmup": [(w["reps"], w["load_kg"]) for w in entry.get("warmups") or []],
    }


def _plan_values(item: Mapping[str, Any]) -> dict[str, Any]:
    """The prescribed values of one saved plan item."""
    return {
        **{key: item[key] for key in (
            "sets", "reps_low", "reps_high", "load_kg", "rir_target",
        )},
        "set_groups": [
            (g["sets"], g["load_kg"], g["reps_low"], g["reps_high"], g["rir_target"])
            for g in item["set_groups"]
        ],
        "warmup": [(w["reps"], w["load_kg"]) for w in item["warmup"]],
    }


def _assert_equal_to_core(
    saved: Mapping[str, Any], entry: Mapping[str, Any], where: str
) -> None:
    """Every field the saved item states must be the core's."""
    expected = _core_values(entry)
    changed = {
        key: (expected[key], value)
        for key, value in saved.items()
        if value != expected[key]
    }
    if changed:
        raise PythonDecided(f"{where}: (core, saved) differ in {changed}")


def _entries(output: Mapping[str, Any]) -> dict[str, Any]:
    return {entry["exercise_id"]: entry for entry in output["assignment"]}


@pytest.mark.parametrize("path", [
    "web", "web_auto", "web_accessory", "web_recovery",
    "worker", "worker_auto", "worker_accessory", "worker_recovery",
])
def test_built_plan_equals_core_output(world, monkeypatch, path):
    """D2: a built plan carries the core's values unchanged."""
    run = PATHS[path](world)
    calls = _record_core(monkeypatch)
    plan = run()
    assert calls and plan["items"]
    entries = _entries(calls[-1][1])
    assert {item["exercise_id"] for item in plan["items"]} == set(entries)
    for item in plan["items"]:
        _assert_equal_to_core(
            _plan_values(item), entries[item["exercise_id"]],
            f"{path} {item['exercise_id']}",
        )


@pytest.mark.parametrize("path", ["cli", "cli_auto", "cli_accessory"])
def test_cli_saved_prescription_equals_core_output(world, monkeypatch, path):
    """D2: the stored CLI prescription carries the core's values unchanged."""
    run = PATHS[path](world)
    calls = _record_core(monkeypatch)
    run()
    rows = world.conn.execute(
        "SELECT exercise_id, sets, reps_low, reps_high, load_kg, rir_target "
        "FROM prescription_item WHERE prescription_id = ("
        "SELECT prescription_id FROM prescription WHERE for_date = ? "
        "ORDER BY created_at DESC LIMIT 1)",
        (FOR_DATE,),
    ).fetchall()
    assert calls and rows
    entries = _entries(calls[-1][1])
    assert {row["exercise_id"] for row in rows} == set(entries)
    for row in rows:
        saved = dict(row)
        exercise_id = saved.pop("exercise_id")
        _assert_equal_to_core(saved, entries[exercise_id], f"{path} {exercise_id}")


@pytest.mark.parametrize("path", [
    "web_swap", "web_add", "phone_swap", "phone_add",
])
def test_changed_item_equals_core_output(world, monkeypatch, path):
    """D2: a swapped or added item carries the core's values unchanged."""
    run = PATHS[path](world)
    calls = _record_core(monkeypatch)
    result = run()
    assert calls
    entry = calls[-1][1]["assignment"][-1]
    if path.startswith("web"):
        item = next(i for i in result["items"] if i["exercise_id"] == entry["exercise_id"])
        saved = _plan_values(item)
    else:
        payload = json.loads(world.conn.execute(
            "SELECT payload_json FROM workout_event "
            "WHERE event_type IN ('substitution', 'addition')"
        ).fetchone()["payload_json"])
        saved = {
            "sets": payload["sets"],
            "load_kg": payload["prefill_load_kg"],
            "set_groups": [
                (g["sets"], g["load_kg"], g["reps_low"], g["reps_high"], g["rir_target"])
                for g in payload["set_groups"]
            ],
        }
    _assert_equal_to_core(saved, entry, f"{path} {entry['exercise_id']}")


def _numbers(value: Any) -> Iterator[float]:
    if isinstance(value, Mapping):
        value = list(value.values())
    if isinstance(value, list):
        for part in value:
            yield from _numbers(part)
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        yield float(value)


@_xfail("C1")
@pytest.mark.parametrize("path", ["web", "worker"])
def test_velocity_targets_equal_core_output(world, monkeypatch, path):
    """D2: each saved velocity target is stated by the core for that exercise."""
    run = PATHS[path](world)
    calls = _record_core(monkeypatch)
    plan = run()
    entries = _entries(calls[-1][1])
    targeted = [item for item in plan["items"] if item["vbt"]]
    assert targeted, "the fixture produced no velocity target"
    for item in targeted:
        stated = set(_numbers(entries[item["exercise_id"]]))
        if item["vbt"]["target_mps"] not in stated:
            raise PythonDecided(f"{path} {item['exercise_id']}: target not in core output")

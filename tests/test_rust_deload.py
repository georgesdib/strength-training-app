"""One-shot narrow deload adapter (#126).

Pins the contract the programme header relies on flag-on:

* the narrow deload document is exported and passed to the one-shot
  `resolver-cli --deload-only` call through the shared Rust process
  runner; core facts are mapped to the existing copy composers;
* the header uses the adapter flag-on, never the Python deload helpers,
  and fails clear when the adapter raises; flag-off never touches it;
* the narrow document matches the full prescription document's deload
  derivation on the synthetic corpus (real binary, same skip/require
  rule as the other Rust lanes).
"""

from __future__ import annotations

import datetime as dt
import json
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from conftest import make_training
from test_rust_corpus import build_synthetic_store

from strength_coach import cli, ios_config, settings_profile
from strength_coach.features import deload as deload_feature
from strength_coach.features import injury_signal, programme
from strength_coach.prescribe import rust_deload, rust_export, rust_prescriber
from strength_coach.prescribe.resolver import ResolverBuildError
from strength_coach.store import db, importer, ios_workflow, repositories
from strength_coach.web import plan_requests
from strength_coach.web import server as web_server

ROOT = Path(__file__).resolve().parents[1]
RUST_CLI = ROOT / "rust" / "target" / "release" / "resolver-cli"
REQUIRE_CLI = (
    os.environ.get("REQUIRE_RUST_CLI") == "1" or os.environ.get("CI") == "true"
)
requires_cli = pytest.mark.skipif(
    not RUST_CLI.exists() and not REQUIRE_CLI,
    reason="release resolver-cli not built (cargo build --release in rust/)",
)

#: A synthetic-corpus date on which a lowered profile spinal cap activates the
#: core's spinal trigger while the Python helper (rule-document cap) sees nothing.
CORE_ONLY_DATE = "2026-07-20"

ROWS = [
    {"Date": "2024-01-01", "Exercise": "Trap Bar Deadlift", "Weight_Used": "180",
     "RIR": "2", "Reps_Done": "3"},
]


@contextmanager
def store_with():
    training = make_training(ROWS)
    store = db.Store(":memory:")
    try:
        importer.import_export(
            store.connection, training,
            training_sha256=importer.sha256_frame(training),
        )
        repositories.append_athlete_profile(
            store.connection,
            effective_from="2024-01-01",
            block_start_date="2024-01-01",
        )
        yield store
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Adapter + header wiring
# ---------------------------------------------------------------------------


def _scheduled_facts(owner_decision=None):
    return {
        "trigger": "scheduled",
        "block_week": 6,
        "applied": False,
        "evidence": {
            "kind": "scheduled",
            "event_id": "scheduled:2024-01-01:2024-02-05",
            "schedule_anchor": "2024-01-01",
            "window_starts_on": "2024-02-05",
            "window_ends_on": "2024-02-11",
            "block_week": 6,
            "every_weeks": 6,
            "postponed_until": None,
            "postponed_window_reached": False,
            "deferred_pending": False,
            "owner_decision": owner_decision,
            "owner_decision_id": 7 if owner_decision else None,
            "owner_decided_on": "2024-02-05" if owner_decision else None,
            "owner_reconsider_after": None,
        },
        "event_id": "scheduled:2024-01-01:2024-02-05",
        "schedule_anchor": "2024-01-01",
        "window_starts_on": "2024-02-05",
        "window_ends_on": "2024-02-11",
        "owner_decision": owner_decision,
        "owner_decision_id": 7 if owner_decision else None,
        "owner_decided_on": "2024-02-05" if owner_decision else None,
        "owner_reconsider_after": None,
    }


def test_deload_preview_composes_copy_from_core_facts(monkeypatch) -> None:
    payload = {
        "applied": None,
        "suggestion": _scheduled_facts(),
        "scheduled": _scheduled_facts(),
        "evaluation": {
            "status": "not_activated",
            "trigger": None,
            "failures": [],
            "spinal": None,
            "local": None,
            "scheduled": {"status": "due"},
        },
    }
    seen: dict[str, Any] = {}

    def build_deload_document(conn, *, for_date, context):
        seen.update(for_date=for_date, presentation=context.presentation)
        return {"schema_version": rust_export.SCHEMA_VERSION, "date": for_date}

    def run_rust_deload_cli(cli_path, timeout_seconds, document):
        seen.update(cli_path=cli_path, timeout=timeout_seconds)
        return payload

    monkeypatch.setattr(rust_export, "build_deload_document", build_deload_document)
    monkeypatch.setattr(
        rust_prescriber, "run_rust_deload_cli", run_rust_deload_cli
    )
    with store_with() as store:
        settings_profile.save(
            store.connection,
            set_values={"rust_resolver.cli_path": "/bin/resolver-cli"},
            effective_from="2000-01-01",
        )
        preview = rust_deload.deload_preview(store.connection, "2024-02-05")
        expected_timeout = settings_profile.state(
            store.connection, "2024-02-05"
        )["resolved"]["rust_resolver.timeout_seconds"]
    assert seen == {
        "for_date": "2024-02-05",
        "presentation": "issuance",
        "cli_path": "/bin/resolver-cli",
        "timeout": expected_timeout,
    }
    assert preview.applied is None
    assert preview.scheduled is not None
    assert preview.scheduled.reason == (
        "scheduled deload (block week 6; every 6 weeks)"
    )
    assert preview.scheduled.window_starts_on == "2024-02-05"
    assert preview.evaluation["status"] == "not_activated"
    assert preview.evaluation["failures"] == []


def _preview(owner_decision=None):
    scheduled = deload_feature.suggestion_decision_from_outcome(
        _scheduled_facts(owner_decision)
    )
    return rust_deload.DeloadPreview(
        applied=None,
        suggestion=scheduled if owner_decision is None else None,
        scheduled=scheduled,
        evaluation={"status": "not_activated", "failures": []},
    )


def test_header_flag_on_uses_deload_adapter(monkeypatch) -> None:
    def forbidden(*_args, **_kwargs):
        raise AssertionError("python deload helpers must not run flag-on")

    monkeypatch.setattr(deload_feature, "reactive_decision", forbidden)
    monkeypatch.setattr(deload_feature, "scheduled_decision", forbidden)
    monkeypatch.setattr(
        rust_deload, "deload_preview", lambda conn, date: _preview()
    )
    with store_with() as store:
        settings_profile.save(
            store.connection,
            set_values={"rust_resolver.enabled": True},
            effective_from="2000-01-01",
        )
        header = programme.header(store.connection, "2024-02-05")
    assert header["deload"]["status"] == "suggested"
    assert header["deload"]["scheduled"]["pending"] is True
    assert header["deload"]["scheduled"]["window_starts_on"] == "2024-02-05"
    assert header["deload"]["evaluation"]["status"] == "not_activated"


def test_header_flag_on_dismissed_event_stays_visible(monkeypatch) -> None:
    monkeypatch.setattr(
        rust_deload, "deload_preview",
        lambda conn, date: _preview(owner_decision="dismissed"),
    )
    with store_with() as store:
        settings_profile.save(
            store.connection,
            set_values={"rust_resolver.enabled": True},
            effective_from="2000-01-01",
        )
        header = programme.header(store.connection, "2024-02-05")
    assert header["deload"]["status"] == "none"
    assert header["deload"]["decision"] == "dismissed"
    assert header["deload"]["scheduled"]["decision_id"] == 7
    assert header["deload"]["scheduled"]["pending"] is False


def test_header_flag_on_missing_binary_fails_clear(monkeypatch) -> None:
    def missing(conn, date):
        raise ResolverBuildError("dispatch", "rust resolver CLI not found")

    monkeypatch.setattr(rust_deload, "deload_preview", missing)
    with store_with() as store:
        settings_profile.save(
            store.connection,
            set_values={"rust_resolver.enabled": True},
            effective_from="2000-01-01",
        )
        with pytest.raises(ResolverBuildError):
            programme.header(store.connection, "2024-02-05")


@pytest.mark.python_paths
def test_header_flag_off_never_touches_deload_adapter(monkeypatch) -> None:
    def forbidden(conn, date):
        raise AssertionError("deload adapter must not run flag-off")

    monkeypatch.setattr(rust_deload, "deload_preview", forbidden)
    with store_with() as store:
        header = programme.header(store.connection, "2024-01-15")
    assert header["deload"]["status"] == "none"


# ---------------------------------------------------------------------------
# Questions asked before a build: one owner per flag state (issue #126)
# ---------------------------------------------------------------------------


def _forbid_python_deload(monkeypatch) -> None:
    """Any Python deload derivation is a failure on a flag-on path."""
    def forbidden(*_args, **_kwargs):
        raise AssertionError("python deload helpers must not run flag-on")

    for name in (
        "reactive_decision", "scheduled_decision", "compose_build_decision",
        "deferral_reconsiderable",
    ):
        monkeypatch.setattr(deload_feature, name, forbidden)


def _enable_rust(conn, **extra) -> None:
    settings_profile.save(
        conn,
        set_values={
            "rust_resolver.enabled": True,
            "rust_resolver.cli_path": str(RUST_CLI),
            **extra,
        },
        effective_from="2000-01-01",
        guard_confirmed=True,
        reason="test policy",
    )


def _policy(conn, day):
    """The resolved deload and injury policy a flag-off caller passes."""
    resolved = settings_profile.feature_settings(conn, day)
    return {
        "config": resolved.deload,
        "injury_config": resolved.injury_config(
            injury_signal.InjuryConfig.load()
        ),
    }


def _queue(conn, **extra):
    return plan_requests.queue_plan_request(
        conn, device_id="phone-1", pairing_device_id="phone-1",
        config=ios_config.load_config(), today="2024-02-05", **extra,
    )


def test_reactive_is_hidden_only_by_an_accepted_scheduled_decision() -> None:
    scheduled = deload_feature.DeloadDecision("s", "scheduled")
    local = deload_feature.DeloadDecision("l", "reactive_local")

    def preview(applied):
        return rust_deload.DeloadPreview(applied, None, None, {})

    assert preview(None).reactive is None
    assert preview(scheduled).reactive is None
    assert preview(local).reactive is local


@requires_cli
def test_core_and_python_answer_the_same_question(monkeypatch) -> None:
    """Same policy, same answer: turning the flag on changes owner, not outcome."""
    with store_with() as store:
        conn = store.connection
        for presentation in ("issuance", "preview", "cli_unconfirmed"):
            python = rust_deload.deload_state(
                conn, "2024-02-05", presentation=presentation,
                issuance_id="issue-1", **_policy(conn, "2024-02-05"),
            )
            assert python.suggestion is not None
            _enable_rust(conn)
            with monkeypatch.context() as patch:
                _forbid_python_deload(patch)
                core = rust_deload.deload_state(
                    conn, "2024-02-05", presentation=presentation,
                    issuance_id="issue-1", **_policy(conn, "2024-02-05"),
                )
            settings_profile.save(
                conn, set_values={"rust_resolver.enabled": False},
                effective_from="2000-01-01", guard_confirmed=True,
                reason="test policy",
            )
            assert (core.suggestion, core.scheduled, core.reactive) == (
                python.suggestion, python.scheduled, python.reactive,
            ), presentation


@requires_cli
def test_plan_request_gate_asks_the_core(monkeypatch) -> None:
    """The phone's confirmation gate, including when a deferral asks again."""
    with store_with() as store:
        conn = store.connection
        _enable_rust(conn)
        conn.execute(
            "INSERT INTO ios_device (device_id, label, token_hash, created_at, kind) "
            "VALUES ('phone-1', 'iPhone', 'hash', '2024-01-01T00:00:00+00:00', 'phone')"
        )
        _forbid_python_deload(monkeypatch)
        # The core reads only decisions recorded by the plan date.
        monkeypatch.setattr(
            ios_workflow, "now",
            lambda: dt.datetime(2024, 2, 5, 9, tzinfo=dt.UTC),
        )
        with pytest.raises(ios_workflow.IOSWorkflowError) as refused:
            _queue(conn)
        pending = refused.value.details["scheduled_deload"]
        assert pending["event_id"] == "scheduled:2024-01-01:2024-02-05"
        assert "full deload" in pending["reason"]

        queued = _queue(
            conn,
            decision_request={
                "event_id": pending["event_id"],
                "decision": "defer",
                "expected_decision_id": None,
            },
            operation_id="defer-1",
        )
        assert queued["issued_plan_id"]
        # A new issuance: the core says the earlier deferral asks again.
        with pytest.raises(ios_workflow.IOSWorkflowError) as again:
            _queue(conn)
        assert again.value.details["scheduled_deload"]["decision_id"] is not None


@requires_cli
def test_web_deload_routes_use_the_core(monkeypatch) -> None:
    """Record a decision, postpone, preview and prescribe without Python triggers."""
    handler = web_server.Handler.__new__(web_server.Handler)
    with store_with() as store:
        conn = store.connection
        repositories.append_athlete_profile(
            conn, effective_from="2024-01-02", block_start_date="2024-01-01",
            max_session_minutes=180,
        )
        _enable_rust(conn)
        _forbid_python_deload(monkeypatch)
        event_id = "scheduled:2024-01-01:2024-02-05"
        body = {"date": "2024-02-05", "session_type": "squat"}

        preview = handler._resolver_preview(conn, dict(body))
        assert preview["ok"], preview
        assert "full deload" in preview["scheduled_suggestion"]
        issued = handler._prescribe(conn, dict(body))
        assert issued["scheduled_deload"]["event_id"] == event_id

        decided = handler._record_deload_decision(conn, {
            "date": "2024-02-05", "event_id": event_id, "decision": "defer",
            "expected_decision_id": None, "operation_id": "web-defer",
        })
        assert decided["decision"].startswith("deferred")
        moved = handler._postpone_deload(conn, {
            "date": "2024-02-05", "event_id": event_id,
            "postponed_until": "2024-02-19",
        })
        assert moved


def test_decision_event_fails_clear_without_a_core_answer(monkeypatch) -> None:
    def missing(*_args, **_kwargs):
        raise ResolverBuildError("dispatch", "rust resolver CLI not found")

    monkeypatch.setattr(rust_deload, "deload_preview", missing)
    _forbid_python_deload(monkeypatch)
    with store_with() as store:
        conn = store.connection
        _enable_rust(conn)
        policy = _policy(conn, "2024-02-05")
        with pytest.raises(ResolverBuildError):
            rust_deload.scheduled_event(
                conn, "2024-02-05", config=policy["config"]
            )
        with pytest.raises(ResolverBuildError):
            rust_deload.deload_state(conn, "2024-02-05", **policy)


@contextmanager
def _flaring_store(path: str = ":memory:"):
    """Synthetic history with a knee flare on its last loaded exposures."""
    store = build_synthetic_store(path, sessions=36)
    try:
        conn = store.connection
        for logged_on in ("2026-07-04", "2026-07-07", "2026-07-10", "2026-07-13"):
            conn.execute(
                "INSERT INTO symptom_log "
                "(logged_on, timing, region, level, created_at) "
                "VALUES (?, 'post_session', 'knee', 2, ?)",
                (logged_on, f"{logged_on}T20:00:00"),
            )
        conn.commit()
        yield store
    finally:
        store.close()


@pytest.mark.python_paths
@requires_cli
@pytest.mark.parametrize("cap", [None, 2.0])
def test_local_rows_match_python_even_when_spinal_takes_precedence(
    monkeypatch, cap,
) -> None:
    """Same regions, scope and evidence from either owner, pre-empted or not."""
    with _flaring_store() as store:
        conn = store.connection
        policy = _policy(conn, CORE_ONLY_DATE)
        python, python_evaluation = rust_deload.local_state(
            conn, CORE_ONLY_DATE, **policy
        )
        assert [row["region"] for row in python] == ["knee"]
        _enable_rust(
            conn, **({} if cap is None else {"spinal.override": {"cap": cap}})
        )
        _forbid_python_deload(monkeypatch)
        monkeypatch.setattr(deload_feature, "local_deloads", None)
        core, evaluation = rust_deload.local_state(conn, CORE_ONLY_DATE, **policy)
        applied = rust_deload.deload_preview(conn, CORE_ONLY_DATE).applied
    assert applied is not None
    assert applied.trigger == ("reactive_local" if cap is None else "reactive")
    assert evaluation["status"] == python_evaluation["status"] == "activated"
    for mine, theirs in zip(core, python, strict=True):
        for key in ("region", "label", "latest", "scope_source", "stale"):
            assert mine[key] == theirs[key], key
        for key in ("exercise_ids", "patterns", "attribution", "attribution_notes"):
            assert list(mine[key]) == list(theirs[key]), key
        assert [
            (row["exposure_on"], row["level"]) for row in mine["exposures"]
        ] == [(row["exposure_on"], row["level"]) for row in theirs["exposures"]]


@requires_cli
def test_cli_status_reports_local_and_spinal_from_the_core(
    tmp_path, monkeypatch, capsys,
) -> None:
    path = tmp_path / "coach.db"
    with _flaring_store(str(path)) as store:
        _enable_rust(store.connection, **{"spinal.override": {"cap": 2.0}})
    _forbid_python_deload(monkeypatch)
    monkeypatch.setattr(deload_feature, "local_deloads", None)
    assert cli.main([
        "--db", str(path), "deload", "status", "--date", CORE_ONLY_DATE,
    ]) == 0
    out = capsys.readouterr().out
    assert "Knee: 2026-07-" in out
    assert "reactive (spinal-loading lifts): 2 consecutive weeks" in out


def test_local_rows_fail_clear_on_a_binary_without_them(monkeypatch) -> None:
    monkeypatch.setattr(
        rust_deload, "deload_preview", lambda conn, date: _preview()
    )
    with store_with() as store:
        _enable_rust(store.connection)
        with pytest.raises(ResolverBuildError, match="rebuild"):
            rust_deload.local_state(
                store.connection, "2024-02-05",
                **_policy(store.connection, "2024-02-05"),
            )


@requires_cli
def test_cli_run_never_switches_the_core_deload_off(
    tmp_path, monkeypatch, capsys,
) -> None:
    """A trigger only the core sees still reduces a CLI session.

    The profile's spinal cap reaches the core's trigger but not the Python one.
    The CLI used to let the Python answer choose a no-deload build, so this
    session was prescribed unreduced while web and iOS reduced it.
    """
    path = tmp_path / "coach.db"
    store = build_synthetic_store(str(path), sessions=36)
    try:
        _enable_rust(store.connection, **{"spinal.override": {"cap": 2.0}})
        policy = _policy(store.connection, CORE_ONLY_DATE)
        assert deload_feature.reactive_decision(
            store.connection, CORE_ONLY_DATE, **policy
        ) is None
    finally:
        store.close()
    built = []
    real_build = cli.build_prescription

    def capture(*args, **kwargs):
        built.append(real_build(*args, **kwargs))
        return built[-1]

    monkeypatch.setattr(cli, "build_prescription", capture)
    cli.main([
        "--db", str(path), "run", "--date", CORE_ONLY_DATE,
        "--session-type", "squat",
    ])
    assert built, capsys.readouterr().out
    assert built[0].notes["deload"]["trigger"] == "reactive"


# ---------------------------------------------------------------------------
# Narrow vs full equivalence on the synthetic corpus (real binary)
# ---------------------------------------------------------------------------


def _narrow_projection_of_full(full: dict[str, Any]) -> dict[str, Any]:
    """The narrow document a full document's facts project to.

    Test-side mirror of the field selection: every row the full
    document carries, slimmed to the narrow shapes. The exporter's
    bounded narrow document must derive identically to this
    unbounded projection — that is what proves the bound drops
    nothing the derivation reads.
    """
    return {
        "schema_version": full["schema_version"],
        "date": full["session"]["date"],
        "block_start_date": full["calendar"]["block_start_date"],
        "deload": full["deload"],
        "symptom_rows": [
            {k: v for k, v in row.items() if k != "recorded_on"}
            for row in full["safety"]["symptom_rows"]
        ],
        "injury_regions": [
            {
                k: v
                for k, v in region.items()
                if k not in ("signal_enabled", "irritants")
            }
            for region in full["safety"]["injury_regions"]
        ],
        "load_weights": full["safety"]["load_weights"],
        "working_sets": [
            {
                "session_id": row["session_id"],
                "exercise_id": row["exercise_id"],
                "date": row["date"],
                "load_kg": row["load_kg"],
                "reps": row["reps"],
                "rir": row["rir"],
            }
            for row in full["history"]["continuity_sets"]
            if row["is_working_set"]
        ],
        "e1rm_applicable": full["history"]["e1rm_applicable"],
        "e1rm_max_usable_reps": full["history"]["e1rm_policy"][
            "max_usable_reps"
        ],
        "exercise_projection": {
            exercise_id: {
                k: v for k, v in entry.items() if k != "volume_target_key"
            }
            for exercise_id, entry in full["volume"][
                "exercise_projection"
            ].items()
        },
        "spinal": {
            "cap": full["constraints"]["spinal"]["cap"],
            "set_factors": full["constraints"]["spinal"]["set_factors"],
            "intensity_factors": full["constraints"]["spinal"][
                "intensity_factors"
            ],
            "costs": full["volume"]["policy"]["spinal"]["costs"],
            "excluded_patterns": full["volume"]["policy"]["spinal"][
                "excluded_patterns"
            ],
        },
    }


@requires_cli
def test_narrow_document_matches_full_document_on_corpus() -> None:
    store = build_synthetic_store(sessions=36)
    try:
        conn = store.connection
        repositories.append_athlete_profile(
            conn,
            effective_from="2026-01-01",
            block_start_date="2026-02-02",
            max_session_minutes=180,
        )
        for logged_on, region, level in [
            ("2026-02-02", "knee", 2),
            ("2026-02-05", "knee", 3),
            ("2026-03-16", "low_back", 2),
            ("2026-03-19", "low_back", 2),
            ("2026-05-04", "shoulder", 0),
        ]:
            conn.execute(
                "INSERT INTO symptom_log "
                "(logged_on, timing, region, level, created_at) "
                "VALUES (?, 'post_session', ?, ?, ?)",
                (logged_on, region, level, f"{logged_on}T20:00:00"),
            )
        conn.commit()
        for for_date in (
            "2026-02-09",
            "2026-03-16",
            "2026-03-23",
            "2026-05-11",
            "2026-09-07",
        ):
            for presentation in ("issuance", "preview", "forecast"):
                context = deload_feature.DeloadContext(
                    presentation=presentation
                )
                narrow = rust_export.build_deload_document(
                    conn, for_date=for_date, context=context
                )
                full = rust_export.build_document(
                    conn,
                    for_date=for_date,
                    session_type="squat",
                    deload_context=context,
                )
                # The narrow document is the smaller export by
                # construction: no pools, no other history.
                assert len(json.dumps(narrow)) < len(json.dumps(full))
                from_narrow = rust_prescriber.run_rust_deload_cli(
                    str(RUST_CLI), 30, narrow
                )
                from_full = rust_prescriber.run_rust_deload_cli(
                    str(RUST_CLI), 30, _narrow_projection_of_full(full)
                )
                assert from_narrow == from_full, (for_date, presentation)
    finally:
        store.close()

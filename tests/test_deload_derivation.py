"""Issue #125: deload trigger/scope derivation ownership.

The flag-off composition restates the core derivation per
presentation; the exporter ships bounded raw rows/policy; the
checker re-derives the structured outcomes and rejects tampering;
the new local-deload settings validate against their vocabularies.
"""

from __future__ import annotations

import copy
import json
from contextlib import contextmanager
from pathlib import Path

import pytest
from conftest import make_training

from strength_coach import settings_profile, settings_registry
from strength_coach.features import deload
from strength_coach.prescribe import rust_export, rust_validity
from strength_coach.store import db, importer, repositories

ROOT = Path(__file__).resolve().parents[1]
# Anchor 2024-01-01, every 6 weeks: due window starts 2024-02-05.
ANCHOR = "2024-01-01"
DUE = "2024-02-05"
ROWS = [
    {"Date": "2024-01-02", "Exercise": "Safety Squat Bar",
     "Weight_Used": "100", "RIR": "2", "Reps_Done": "5"},
]


@contextmanager
def anchored_store():
    training = make_training(ROWS)
    store = db.Store(":memory:")
    try:
        importer.import_export(
            store.connection, training,
            training_sha256=importer.sha256_frame(training),
        )
        repositories.append_athlete_profile(
            store.connection, effective_from="2000-01-01",
            sessions_per_week_target=3, max_session_minutes=120,
            block_start_date=ANCHOR,
        )
        yield store
    finally:
        store.close()


def compose(conn, presentation, **kwargs):
    return deload.compose_build_decision(
        conn, DUE,
        deload.DeloadContext(presentation=presentation, **kwargs),
        config=deload.DeloadConfig.load(),
    )


def record(conn, decision, *, issuance_id="issue-1", operation="op-1"):
    event = deload.scheduled_decision(
        conn, DUE, config=deload.DeloadConfig.load(), include_deferred=True,
    )
    assert event is not None
    return deload.record_scheduled_decision(
        conn, event=event, decision=decision,
        expected_decision_id=event.owner_decision_id,
        operation_id=operation, issuance_id=issuance_id,
        decided_at=f"{DUE}T08:00:00+00:00",
    )


def test_presentations_compose_the_due_event():
    with anchored_store() as store:
        conn = store.connection
        applied, suggestion, _ = compose(conn, "issuance", issuance_id="i1")
        assert applied is None
        assert suggestion is not None and suggestion.block_week == 6
        applied, suggestion, _ = compose(conn, "forecast")
        assert applied is None and suggestion is not None
        applied, suggestion, _ = compose(conn, "cli_confirmed")
        assert applied is not None and applied.scope == "full"
        assert suggestion is None
        applied, suggestion, _ = compose(conn, "cli_unconfirmed")
        assert applied is None and suggestion is not None
        applied, suggestion, diagnostics = compose(conn, "none")
        assert applied is None and suggestion is None
        assert diagnostics == {"status": "not_evaluated"}


def test_accepted_applies_full_and_dismissed_stays_quiet():
    with anchored_store() as store:
        conn = store.connection
        record(conn, "accept")
        applied, suggestion, _ = compose(conn, "issuance", issuance_id="i2")
        assert applied is not None and applied.trigger == "scheduled"
        assert applied.scope == "full" and suggestion is None
        # Forecast never applies a scheduled event, even accepted.
        applied, suggestion, _ = compose(conn, "forecast")
        assert applied is None and suggestion is None
    with anchored_store() as store:
        conn = store.connection
        record(conn, "dismiss")
        applied, suggestion, _ = compose(conn, "issuance", issuance_id="i2")
        assert applied is None and suggestion is None


def test_deferral_presentability_is_decided_by_issuance():
    with anchored_store() as store:
        conn = store.connection
        record(conn, "defer", issuance_id="issue-1")
        _applied, suggestion, _ = compose(conn, "issuance", issuance_id="issue-1")
        assert suggestion is None
        _applied, suggestion, _ = compose(conn, "issuance", issuance_id="issue-2")
        assert suggestion is not None
        # Preview has no issuance to spend, so the deferral is shown.
        _applied, suggestion, _ = compose(conn, "preview")
        assert suggestion is not None
        # Forecast does not present a deferral.
        _applied, suggestion, _ = compose(conn, "forecast")
        assert suggestion is None


def test_pending_owner_overlay_applies_before_the_ledger_write():
    with anchored_store() as store:
        conn = store.connection
        event = deload.scheduled_decision(
            conn, DUE, config=deload.DeloadConfig.load(), include_deferred=True,
        )
        assert event is not None
        applied, suggestion, _ = compose(
            conn, "issuance", issuance_id="i1",
            pending_owner_decision="accepted",
            pending_event_id=event.event_id,
        )
        assert applied is not None and applied.scope == "full"
        assert suggestion is None
        applied, suggestion, _ = compose(
            conn, "issuance", issuance_id="i1",
            pending_owner_decision="deferred",
            pending_event_id=event.event_id,
        )
        assert applied is None and suggestion is None


def test_pending_overlay_drops_the_prior_ledger_identity():
    with anchored_store() as store:
        conn = store.connection
        event = deload.scheduled_decision(
            conn, DUE, config=deload.DeloadConfig.load(), include_deferred=True,
        )
        assert event is not None
        record(conn, "defer", issuance_id="issue-1")
        applied, suggestion, _ = compose(
            conn, "issuance", issuance_id="issue-2",
            pending_owner_decision="accepted",
            pending_event_id=event.event_id,
        )
    assert applied is not None
    assert applied.owner_decision == "accepted"
    assert applied.owner_decision_id is None
    assert applied.owner_decided_on is None
    assert applied.owner_reconsider_after is None
    assert suggestion is None


def test_frozen_schedule_derives_from_the_answered_state():
    with anchored_store() as store:
        conn = store.connection
        frozen = deload.schedule_rows(conn, DUE, ANCHOR)
        record(conn, "accept")
        applied, suggestion, _ = compose(
            conn, "issuance", issuance_id="i2", frozen_schedule=frozen,
        )
        assert applied is None and suggestion is not None
        applied, _suggestion, _ = compose(conn, "issuance", issuance_id="i2")
        assert applied is not None and applied.scope == "full"


def test_schedule_rows_are_bounded_with_cancellation_closure():
    with anchored_store() as store:
        conn = store.connection
        # A break entirely before the anchor cannot shift it.
        repositories.append_declared_break(
            conn, starts_on="2023-12-01", ends_on="2023-12-10", reason="holiday",
        )
        covering = repositories.append_declared_break(
            conn, starts_on="2024-01-20", ends_on="2024-01-27", reason="holiday",
        )
        repositories.append_declared_break(
            conn, starts_on="2024-01-20", ends_on="2024-01-27", reason="holiday",
            cancels_break_id=covering,
        )
        rows = deload.schedule_rows(conn, DUE, ANCHOR)
        break_ids = {row["break_id"] for row in rows["breaks"]}
        assert covering in break_ids
        assert len(break_ids) == 2  # covering + its cancellation row
        # Ledger rows after the session date are outside the bound.
        record(conn, "accept")
        rows = deload.schedule_rows(conn, "2024-02-04", ANCHOR)
        assert rows["decisions"] == []


def test_exporter_ships_raw_policy_and_rows():
    with anchored_store() as store:
        conn = store.connection
        document = rust_export.build_document(
            conn, for_date=DUE, session_type="squat", seed=42,
            deload_context=deload.DeloadContext(
                presentation="issuance", issuance_id="i1",
            ),
        )
    assert document["schema_version"] == 35
    assert "applied" not in document["deload"]
    assert "suggestion" not in document["deload"]
    assert document["deload"]["schedule"]["presentation"] == "issuance"
    assert document["deload"]["policy"]["reactive"]["local"] == {
        "enabled": True, "scope": "attributed", "lookback_days": 21,
        "scope_confidences": ["likely", "strong"],
    }
    assert document["safety"]["load_weights"] == {"direct": 2, "indirect": 1}
    for region in document["safety"]["injury_regions"]:
        assert region["label"]
        assert isinstance(region["deload_enabled"], bool)
        assert isinstance(region["attribution_scope_enabled"], bool)
        assert region["min_session_load"] >= 1
    low_back = next(
        region for region in document["safety"]["injury_regions"]
        if region["region"] == "low_back"
    )
    assert low_back["attribution_scope_enabled"] is False
    for entry in document["volume"]["exercise_projection"].values():
        assert entry["label"]


def _fixture_pair():
    document = json.loads(
        (ROOT / "rust/fixtures/session-input.json").read_text()
    )
    output = json.loads(
        (ROOT / "rust/fixtures/session-output-resolved.json").read_text()
    )
    return document, output


def test_checker_rederives_and_rejects_tampering():
    document, output = _fixture_pair()
    assert rust_validity.validate_output(document, output) == []

    tampered = copy.deepcopy(output)
    tampered["diagnostics"]["deload_suggestion"]["block_week"] = 7
    codes = [v.code for v in rust_validity.validate_output(document, tampered)]
    assert "deload_mismatch" in codes

    tampered = copy.deepcopy(output)
    tampered["diagnostics"]["deload_evaluation"]["status"] = "not_activated"
    codes = [v.code for v in rust_validity.validate_output(document, tampered)]
    assert "deload_mismatch" in codes

    tampered = copy.deepcopy(output)
    tampered["warnings"].append(
        {"code": "deload_suggestion", "message": "copy", "slot_id": None}
    )
    codes = [v.code for v in rust_validity.validate_output(document, tampered)]
    assert "deload_mismatch" in codes

    supplied = copy.deepcopy(document)
    supplied["deload"]["applied"] = None
    with pytest.raises(ValueError, match="core-derived"):
        rust_validity.prepare_document(supplied)


def test_local_deload_settings_validate_against_vocabularies():
    with anchored_store() as store:
        conn = store.connection
        settings_profile.save(
            conn,
            set_values={
                "deload.reactive.local.scope": "mapped",
                "deload.reactive.local.scope_confidences": ["strong"],
                "injuries.regions.low_back.attribution_scope": True,
            },
            effective_from="2000-01-01",
        )
        resolved = settings_profile.feature_settings(conn, DUE)
        assert resolved.deload.local_scope == "mapped"
        assert resolved.deload.local_scope_confidences == ("strong",)
        assert resolved.injuries.regions["low_back"].attribution_scope_enabled is True
        with pytest.raises(ValueError):
            settings_profile.save(
                conn,
                set_values={
                    "deload.reactive.local.scope_confidences": ["certain"],
                },
                effective_from="2000-01-01",
            )
        with pytest.raises(ValueError):
            settings_profile.save(
                conn,
                set_values={
                    "injuries.regions.nope.attribution_scope": True,
                },
                effective_from="2000-01-01",
            )


def test_retired_anchor_required_override_is_dropped_on_read():
    with anchored_store() as store:
        repositories.append_settings_profile(
            store.connection, effective_from="2000-01-01",
            overrides={"deload.scheduled.anchor_required": True, "resolver.enabled": False},
        )
        row = settings_profile.latest(store.connection, DUE)
    assert row is not None
    assert row["overrides"] == {"resolver.enabled": False}


def test_local_deload_settings_have_generic_web_editors():
    by_key = settings_registry.BY_KEY
    assert "deload.scheduled.anchor_required" not in by_key
    expected = {
        "deload.reactive.local.enabled": ("Deload", "bool", True),
        "deload.reactive.local.scope": ("Deload", "str", "attributed"),
        "deload.reactive.local.lookback_days": ("Deload", "int", 21),
        "deload.reactive.local.scope_confidences": (
            "Deload", "list", ["likely", "strong"]
        ),
        "injuries.regions.low_back.attribution_scope": (
            "Injuries", "bool", False
        ),
    }
    for key, (group, kind, default) in expected.items():
        definition = by_key[key]
        assert (definition.group, definition.kind, definition.default) == (
            group, kind, default
        )
        assert definition.description
    assert by_key["deload.reactive.local.scope"].choices == (
        "attributed", "mapped"
    )
    js = (ROOT / "strength_coach/web/static/settings.js").read_text()
    # The generic profile renderer is the editor for both groups: bool
    # checkboxes, choice selects and JSON textareas for list settings.
    assert 'setting.group === "Volume"' in js
    assert 'setting.kind === "table" || setting.kind === "list"' in js
    assert "data-profile-key" in js

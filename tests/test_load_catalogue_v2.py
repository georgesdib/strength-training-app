"""Exact load catalogue v2 (issue #137, owner option B).

The Rust core derives the table (Rust-to-Rust consistency tests
live in `rust/resolver-core/src/catalogue.rs`); these tests pin
the adapter contract around it: the exporter requests a
catalogue only when issuance asks, the iOS worker stores the
Rust catalogue and never calls the Python v1 builder flag-on,
catalogue failure is best-effort, flag-off still builds v1, and
the server's verification lookup reads v2 exactly as the client
does. Synthetic data only.
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path

import pytest
from conftest import make_training

from strength_coach.prescribe import catalogue, rust_export, rust_prescriber
from strength_coach.prescribe.models import Prescription
from strength_coach.store import db, importer
from strength_coach.web import ios_plan_worker

ROWS = [
    {"Date": "2024-01-01", "Exercise": "Competition Squat", "Weight_Used": "140",
     "RIR": "2", "Reps_Done": "3"},
    {"Date": "2024-01-01", "Exercise": "Competition Bench Press", "Weight_Used": "100",
     "RIR": "2", "Reps_Done": "5"},
]
TODAY = "2024-01-02"


@contextmanager
def store_with(rows=ROWS):
    training = make_training(rows)
    store = db.Store(":memory:")
    try:
        importer.import_export(
            store.connection, training,
            training_sha256=importer.sha256_frame(training),
        )
        yield store.connection
    finally:
        store.close()


def _v2_catalogue() -> dict:
    """A synthetic v2 document: table, scalar, dose, refusal."""
    loads = [None] * 120
    rirs = [None] * 120
    for reps in range(1, 21):
        for rir in range(6):
            index = (reps - 1) * 6 + rir
            loads[index] = 100.0 - reps - rir
            rirs[index] = min(5, rir + 1)  # continuity bump stated in the table
    entry = {
        "available": True,
        "unavailable_reason": None,
        "unavailable_detail": None,
        "bodyweight": False,
        "power": False,
        "time_based": False,
        "increment_kg": 2.5,
        "load_source": "e1rm",
        "load_unknown_reason": None,
        "sets_cap": None,
        "sets_delta": 0,
        "dose_load_kg": None,
        "dose_sets_cap": None,
        "essential": {"load_kg": loads, "effective_rir": rirs},
        "accessory": None,  # identical to essential
        "vbt_targets": {
            "5": {
                "target_mps": 0.42, "low_mps": 0.40, "high_mps": 0.44,
                "rep_count": 5, "rir_low": 1, "rir_high": 3,
                "scope": "lift", "n_sets": 12, "n_sessions": 4,
            }
        },
    }
    dose = dict(entry, dose_load_kg=0.0, dose_sets_cap=2, sets_cap=2,
                essential={"load_kg": 0.0, "effective_rir": 3}, vbt_targets={})
    refused = dict(entry, available=False, unavailable_reason="cannot_do",
                   unavailable_detail="rated cannot do", essential=None,
                   accessory=None, vbt_targets={})
    cold = dict(entry, load_source="unknown",
                load_unknown_reason="no_e1rm_basis",
                essential={"load_kg": None, "effective_rir": 2}, vbt_targets={})
    return {
        "catalogue_version": "load-catalogue/v2",
        "as_of": TODAY,
        "grid": {"reps_min": 1, "reps_max": 20, "rir_min": 0, "rir_max": 5},
        "exercises": {
            "squat": entry, "erector": dose, "refused": refused, "cold": cold,
        },
    }


def test_v2_lookup_is_exact_table_readback():
    shipped = _v2_catalogue()
    resolved = catalogue.prescription_from_catalogue(
        shipped, exercise_id="squat", essential=True, reps_low=5, rir=2, sets=3,
        groups=[{"sets": 1, "reps_low": 3, "rir_target": 1, "load_kg": 999.0}],
    )
    assert resolved["load_kg"] == 100.0 - 5 - 2
    assert resolved["effective_rir"] == 3
    assert resolved["prefill_source"] == "catalogue_table"
    assert resolved["set_groups"][0]["load_kg"] == 100.0 - 3 - 1
    assert resolved["vbt_target"]["target_mps"] == 0.42
    # Accessory identical to essential when omitted.
    accessory = catalogue.prescription_from_catalogue(
        shipped, exercise_id="squat", essential=False, reps_low=5, rir=2, sets=3,
    )
    assert accessory["load_kg"] == resolved["load_kg"]
    # No VBT target at a rep count the calibration did not state.
    other = catalogue.prescription_from_catalogue(
        shipped, exercise_id="squat", essential=True, reps_low=8, rir=2, sets=3,
    )
    assert other["vbt_target"] is None


def test_v2_lookup_refusals_and_grid_bounds():
    shipped = _v2_catalogue()
    refused = catalogue.prescription_from_catalogue(
        shipped, exercise_id="refused", essential=True, reps_low=5, rir=2, sets=3,
    )
    assert refused["load_kg"] is None
    assert refused["reason"] == "cannot_do"

    outside = catalogue.prescription_from_catalogue(
        shipped, exercise_id="squat", essential=True, reps_low=25, rir=2, sets=3,
    )
    assert outside["load_kg"] is None
    assert outside["reason"] == "outside_catalogue_grid"

    no_rir = catalogue.prescription_from_catalogue(
        shipped, exercise_id="squat", essential=True, reps_low=5, rir=None, sets=3,
    )
    assert no_rir["reason"] == "outside_catalogue_grid"

    cold = catalogue.prescription_from_catalogue(
        shipped, exercise_id="cold", essential=True, reps_low=5, rir=2, sets=3,
    )
    assert cold["load_kg"] is None
    assert cold["reason"] == "no_e1rm_basis"
    assert cold["effective_rir"] == 2


def test_v2_dose_caps_sets_and_load():
    shipped = _v2_catalogue()
    resolved = catalogue.prescription_from_catalogue(
        shipped, exercise_id="erector", essential=False, reps_low=12, rir=2, sets=4,
        groups=[{"sets": 2, "reps_low": 12, "rir_target": 2, "load_kg": 50.0}],
    )
    assert resolved["load_kg"] == 0.0
    assert resolved["sets"] == 2
    assert resolved["prefill_source"] == "flare_dose"
    assert resolved["set_groups"] == []


def test_exporter_requests_catalogue_only_when_asked():
    with store_with() as conn:
        plain = rust_export.build_document(
            conn, for_date=TODAY, session_type="squat", seed=42,
        )
        assert plain["schema_version"] == 26
        assert "catalogue" not in plain

        asked = rust_export.build_document(
            conn, for_date=TODAY, session_type="squat", seed=42,
            request_catalogue=True,
        )
        # The plan document is untouched by the request.
        assert {k: v for k, v in asked.items() if k != "catalogue"} == plain
        request = asked["catalogue"]
        assert len(request["exercises"]) >= 100
        ids = [row["exercise_id"] for row in request["exercises"]]
        assert ids == sorted(ids)
        assert set(request["equivalents"]) == set(ids)
        assert request["quality_stop"]


def _prescription(**overrides) -> Prescription:
    fields = {
        "for_date": TODAY,
        "session_type": "squat",
        "fallback_level": "full",
        "rule_document_version": "test",
        "items": (),
    }
    fields.update(overrides)
    return Prescription(**fields)


def _row() -> dict:
    return {
        "issued_plan_id": "plan-1",
        "for_date": TODAY,
        "requested_session_type": "squat",
        "settings_json": "{}",
        "build_inputs_json": "{}",
    }


def _build(monkeypatch, prescription, *, python_catalogue):
    monkeypatch.setattr(
        ios_plan_worker, "build_prescription",
        lambda conn, **kwargs: prescription,
    )
    monkeypatch.setattr(
        ios_plan_worker, "_serialize_plan",
        lambda p: {"session_type": "squat", "items": []},
    )
    calls = []

    def fake_build_catalogue(conn, *, for_date, session_type):
        calls.append((for_date, session_type))
        return python_catalogue

    monkeypatch.setattr(catalogue, "build_catalogue", fake_build_catalogue)
    with store_with() as conn:
        plan_json, resolved_type, load_catalogue = ios_plan_worker.build_plan(
            conn, _row()
        )
    return plan_json, resolved_type, load_catalogue, calls


def test_worker_stores_rust_catalogue_and_never_builds_python(monkeypatch):
    shipped = _v2_catalogue()
    prescription = _prescription(
        load_catalogue=shipped, catalogue_via_resolver=True,
    )
    _, _, load_catalogue, calls = _build(
        monkeypatch, prescription, python_catalogue={"catalogue_version": "v1"},
    )
    assert calls == []
    assert json.loads(load_catalogue)["catalogue_version"] == "load-catalogue/v2"


def test_worker_catalogue_error_is_best_effort(monkeypatch):
    prescription = _prescription(
        load_catalogue=None,
        load_catalogue_error={"code": "catalogue_request_invalid", "message": "x"},
        catalogue_via_resolver=True,
    )
    plan_json, _, load_catalogue, calls = _build(
        monkeypatch, prescription, python_catalogue={"catalogue_version": "v1"},
    )
    assert json.loads(plan_json)["session_type"] == "squat"
    assert load_catalogue is None
    assert calls == []  # no Python fallback on the Rust path


def test_worker_flag_off_still_builds_python_v1(monkeypatch):
    prescription = _prescription()  # flag-off: no resolver catalogue
    _, _, load_catalogue, calls = _build(
        monkeypatch, prescription,
        python_catalogue={"catalogue_version": "load-catalogue/v1", "exercises": {}},
    )
    assert calls == [(TODAY, "squat")]
    assert json.loads(load_catalogue)["catalogue_version"] == "load-catalogue/v1"


def test_catalogue_from_output_best_effort():
    shipped = _v2_catalogue()
    assert rust_prescriber.catalogue_from_output(
        {"load_catalogue": shipped, "load_catalogue_error": None}
    ) == (shipped, None)
    catalogue_out, error = rust_prescriber.catalogue_from_output(
        {"load_catalogue": None,
         "load_catalogue_error": {"code": "catalogue_derivation_failed", "message": "m"}}
    )
    assert catalogue_out is None
    assert error["code"] == "catalogue_derivation_failed"
    catalogue_out, error = rust_prescriber.catalogue_from_output(
        {"load_catalogue": {"catalogue_version": "load-catalogue/v1"}}
    )
    assert catalogue_out is None
    assert error["code"] == "catalogue_malformed"
    catalogue_out, error = rust_prescriber.catalogue_from_output({})
    assert catalogue_out is None
    assert error["code"] == "catalogue_missing"


def test_request_flag_is_part_of_the_input_digest():
    from strength_coach.prescribe import gather
    from strength_coach.prescribe.inputs import SCHEMA_VERSION, PrescriptionInputs

    with store_with() as conn:
        from strength_coach.prescribe.store_view import StoreView

        view = StoreView.from_connection(conn, TODAY)
        base = {
            "schema_version": SCHEMA_VERSION,
            "for_date": TODAY,
            "session_type": "squat",
            "history": gather.history_inputs(conn, e1rm_rep_caps=(10, 20)),
            "profile": gather.profile_inputs(conn, TODAY),
            "dated": gather.dated_state_inputs(conn, TODAY),
            "config": view.config,
            "catalogue": gather.catalogue_inputs(),
            "document": None,
            "derived": gather.derived_inputs(view, window_days=84),
        }
        plain = PrescriptionInputs(**base)
        asked = PrescriptionInputs(**base, request_load_catalogue=True)
        assert plain.digest() != asked.digest()


RUST_CLI = Path(__file__).resolve().parents[1] / "rust" / "target" / "release" / "resolver-cli"
REQUIRE_CLI = os.environ.get("REQUIRE_RUST_CLI") == "1" or os.environ.get("CI") == "true"


@pytest.mark.skipif(
    not RUST_CLI.exists() and not REQUIRE_CLI,
    reason="release resolver-cli not built (cargo build --release in rust/)",
)
def test_one_call_returns_plan_and_exact_catalogue():
    """End to end: one CLI call, plan unchanged, catalogue exact."""
    with store_with() as conn:
        plain = rust_export.build_document(
            conn, for_date=TODAY, session_type="squat", seed=42,
        )
        asked = rust_export.build_document(
            conn, for_date=TODAY, session_type="squat", seed=42,
            request_catalogue=True,
        )
    plain_out = rust_prescriber.run_rust_cli(str(RUST_CLI), 60, plain)
    asked_out = rust_prescriber.run_rust_cli(str(RUST_CLI), 60, asked)
    assert plain_out["status"] == asked_out["status"] == "resolved"
    assert plain_out["load_catalogue"] is None
    assert plain_out["load_catalogue_error"] is None
    # Requesting the catalogue cannot move the plan.
    assert asked_out["assignment"] == plain_out["assignment"]
    shipped, error = rust_prescriber.catalogue_from_output(asked_out)
    assert error is None
    assert shipped["catalogue_version"] == "load-catalogue/v2"
    assert shipped["grid"] == {"reps_min": 1, "reps_max": 20, "rir_min": 0, "rir_max": 5}
    assert len(shipped["exercises"]) >= 100
    squat = shipped["exercises"]["competition_squat"]
    assert squat["available"]
    resolved = catalogue.prescription_from_catalogue(
        shipped, exercise_id="competition_squat", essential=True,
        reps_low=5, rir=2, sets=3,
    )
    assert resolved["load_kg"] is not None and resolved["load_kg"] > 0

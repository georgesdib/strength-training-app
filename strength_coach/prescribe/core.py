"""The prescription core as a command: gather a document, build, print canonical JSON.

This is the entry point the boundary exists for. `build_from_inputs` is a function of its
argument, so the same request must produce the same bytes whether it runs inside the server,
inside a test, or here. The command is how that claim is checked from outside Python, and how a
future port would consume the engine.

Two things it deliberately does **not** do:

- It does not write. `build_prescription` persists the pending VBT calibration rows because it
  is the outermost caller on the adapter path; this command has no store to write to and never
  gains one. A prescription printed here can therefore cite a calibration id whose row does not
  exist, which is harmless: nothing resolves those ids back to rows, they are provenance
  strings (see `Prescription.calibration_ids`).
- It does not accept `apply_selection`. Exercise selection needs the build's live rule context,
  which only the adapter can supply, so the flag is rejected rather than silently ignored.

Usage:

    python -m strength_coach.prescribe.core --db data/coach.db --date 2024-01-15 \\
        --session-type squat --save-document /tmp/inputs.json > plan.json

    python -m strength_coach.prescribe.core --replay /tmp/inputs.json

The printed output is the canonical prescription payload: sorted keys, compact separators, and
the same float handling the fingerprint uses. Two runs of the same request produce identical
bytes. The saved *input* document is a separate versioned format (`document.py`): it preserves
mapping order, container kinds, dataframe dtypes and missing-value kinds, which the fingerprint
canonicaliser deliberately does not. `--replay` opens no database and reads no `config/`.
"""

from __future__ import annotations

import json
from typing import Any

from strength_coach.prescribe import gather
from strength_coach.prescribe.canonical import canonical_json
from strength_coach.prescribe.engine import build_from_inputs
from strength_coach.prescribe.inputs import (
    SCHEMA_VERSION,
    HistoryInputs,
    PrescriptionInputs,
)


def document_for(
    conn,
    *,
    for_date: str,
    session_type: str,
    window_days: int | None = None,
) -> PrescriptionInputs:
    """Gather the input document for one request from a live connection.

    This is the same gathering `build_prescription` performs, exposed so the command and the
    parity harness describe the request the same way. `window_days` defaults to the build's own
    e1RM window, so the gathered calibration factors are the ones the build would compute.
    """
    from strength_coach.prescribe.store_view import StoreView

    view = StoreView.from_connection(conn, for_date)
    history = gather.history_inputs(conn)
    return PrescriptionInputs(
        schema_version=SCHEMA_VERSION,
        for_date=for_date,
        session_type=session_type,
        history=HistoryInputs(sets=history.sets, sessions=history.sessions),
        profile=gather.profile_inputs(conn, for_date),
        dated=gather.dated_state_inputs(conn, for_date),
        config=view.config,
        catalogue=gather.catalogue_inputs(),
        derived=gather.derived_inputs(
            view,
            window_days=(
                window_days
                if window_days is not None
                else view.features.thresholds.e1rm_window_days
            ),
            # The resolver reads choice history and performed-slot exposure through the store;
            # a document has no connection, so this is the only gathering that carries them.
            session_type=session_type,
        ),
        document=None,
    )


def prescription_payload(prescription) -> dict[str, Any]:
    """The comparable form of a prescription.

    Every field that a caller can observe is included, so a parity diff is diagnostic rather
    than a bare "something moved". `executable` and `constraint_vetoes` are derived properties
    and are carried too, because they are what the athlete and the caller actually act on.
    """
    return {
        "for_date": prescription.for_date,
        "session_type": prescription.session_type,
        "fallback_level": prescription.fallback_level,
        "rule_document_version": prescription.rule_document_version,
        "items": [_item_payload(item) for item in prescription.items],
        "time_cap_s": prescription.time_cap_s,
        "warnings": list(prescription.warnings),
        "issues": list(prescription.issues),
        "calibration_ids": list(prescription.calibration_ids),
        "notes": prescription.notes,
        "executable": prescription.executable,
        "constraint_vetoes": list(prescription.constraint_vetoes),
    }


def _item_payload(item) -> dict[str, Any]:
    """One item as plain data, including the provenance fields a diff should surface."""
    payload: dict[str, Any] = {
        "order_index": item.order_index,
        "exercise_id": item.exercise_id,
        "sets": item.sets,
        "reps_low": item.reps_low,
        "reps_high": item.reps_high,
        "reps_unit": item.reps_unit,
        "load_kg": item.load_kg,
        "load_basis": item.load_basis,
        "rounding_increment_kg": item.rounding_increment_kg,
        "rir_target": item.rir_target,
        "rest_s": item.rest_s,
        "essential": item.essential,
        "rationale_refs": list(item.rationale_refs),
        "substitution_for": item.substitution_for,
        "time_cap_s": item.time_cap_s,
        "unknown_load_reason": item.unknown_load_reason,
        "velocity_target": item.velocity_target,
        "vbt_basis": item.vbt_basis,
        "e1rm_source_sets": item.e1rm_source_sets,
        "e1rm_kg": item.e1rm_kg,
        "e1rm_ref": item.e1rm_ref,
    }
    if item.vbt is not None:
        payload["vbt"] = {
            "target_mps": item.vbt.target_mps,
            "low_mps": item.vbt.low_mps,
            "high_mps": item.vbt.high_mps,
            "rep_count": item.vbt.rep_count,
            "rir_low": item.vbt.rir_low,
            "rir_high": item.vbt.rir_high,
            "scope": item.vbt.scope,
            "family": item.vbt.family,
            "n_sets": item.vbt.n_sets,
            "n_sessions": item.vbt.n_sessions,
        }
    else:
        payload["vbt"] = None
    return payload


def render(payload: dict[str, Any], *, pretty: bool) -> str:
    """The output bytes.

    Canonical by default: it is the byte-stable form, so two runs are identical and a parity
    diff is exact. `--pretty` is for reading, and is explicitly *not* the stable form.
    """
    if pretty:
        return json.dumps(_plain(payload), indent=2, sort_keys=True, allow_nan=False) + "\n"
    return canonical_json(payload, path="prescription") + "\n"


def _plain(value: Any) -> Any:
    """Unwrap the canonical tags into ordinary JSON, for `--pretty` only."""
    if isinstance(value, dict) and "__type__" in value:
        kind = value["__type__"]
        if kind == "mapping":
            return {str(key): _plain(item) for key, item in value["items"]}
        if kind == "sequence":
            return [_plain(item) for item in value["items"]]
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def run(
    conn,
    *,
    for_date: str,
    session_type: str,
    window_days: int | None = None,
) -> dict[str, Any]:
    """Gather, build from the document, and return the comparable payload.

    Split out of `main` so the parity harness can call exactly what the command does without
    going through argv and stdout.
    """
    document = document_for(
        conn, for_date=for_date, session_type=session_type, window_days=window_days,
    )
    return prescription_payload(build_from_inputs(document))


def main(argv: list[str] | None = None) -> int:
    """The command entry point. The store-touching half lives in `core_cli`."""
    from strength_coach.prescribe import core_cli

    return core_cli.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())

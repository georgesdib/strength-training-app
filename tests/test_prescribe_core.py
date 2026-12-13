"""Parity and boundary guards for the prescription core.

Three properties, each of which would silently revert if nothing checked it:

1. **Parity.** The command and an in-process build from the same document produce identical
   bytes. They share `core.run`, so this pins the wiring: the command must not add, drop or
   reorder anything on its way to stdout.
2. **Determinism.** Two runs of the same request are byte-identical. A build that read a clock,
   a file or an unordered mapping would fail here.
3. **The import guard.** `core`, `inputs` and `canonical` import no database, no `paths` and no
   `sqlite3`. This is what stops the boundary eroding: the next feature reaches for a
   connection, and the test says no.

`store_view` is deliberately outside the guard. It is the one module whose job is to delegate
to `strength_coach.store.queries` — the approved decision that keeps one implementation of each
read — so banning that import there would contradict the design rather than protect it.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import make_training

from strength_coach.prescribe import core
from strength_coach.prescribe.engine import build_from_inputs, build_prescription
from strength_coach.store import db, importer, repositories

ROWS = [
    {"Date": "2024-01-02", "Exercise": "Trap Bar Deadlift", "Weight_Used": "150",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-01-04", "Exercise": "Trap Bar Deadlift", "Weight_Used": "155",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-01-09", "Exercise": "Trap Bar Deadlift", "Weight_Used": "152.5",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-01-11", "Exercise": "Safety Squat Bar", "Weight_Used": "100",
     "RIR": "2", "Reps_Done": "5"},
]

#: Modules the import guard covers.
_GUARDED = ("core.py", "inputs.py", "canonical.py")

#: Imports the core may not make.
_FORBIDDEN = ("sqlite3", "strength_coach.store", "strength_coach.utils.paths")


@pytest.fixture()
def store(tmp_path):
    """A file-backed store, because the command opens one by path."""
    path = tmp_path / "coach.db"
    instance = db.Store(str(path))
    training = make_training(ROWS)
    importer.import_export(
        instance.connection, training,
        training_sha256=importer.sha256_frame(training),
    )
    repositories.append_athlete_profile(
        instance.connection,
        effective_from="2000-01-01",
        sessions_per_week_target=3,
        max_session_minutes=120,
    )
    # Populate the dated reads too, so "every field is gathered" is tested against a document
    # with something in it rather than an empty one.
    from strength_coach.utils import exercises

    for exercise_id in exercises.taxonomy().entities:
        repositories.append_exercise_suitability(
            instance.connection,
            exercise_id=exercise_id,
            rated_on="2024-01-01",
            can_do=True,
            will_do=True,
            feels_bad=False,
        )
    repositories.append_e1rm_override(
        instance.connection,
        exercise_id="safety_squat_bar",
        e1rm_kg=120.0,
        effective_from="2024-01-01",
        source="user",
    )
    repositories.append_declared_break(
        instance.connection,
        starts_on="2023-12-20",
        ends_on="2023-12-27",
        reason="holiday",
    )
    try:
        yield instance, path
    finally:
        instance.close()


def test_the_command_and_an_in_process_build_agree(store) -> None:
    """The command is the library call plus argv and stdout, nothing else."""
    instance, path = store
    in_process = core.run(instance.connection, for_date="2024-01-15", session_type="squat")

    completed = subprocess.run(
        [
            sys.executable, "-m", "strength_coach.prescribe.core",
            "--db", str(path), "--date", "2024-01-15", "--session-type", "squat",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    from_command = json.loads(completed.stdout)

    # The command prints the canonical form, which tags sequences and mappings. Untag it and
    # compare the payloads: the command must not add, drop or reorder anything.
    assert _untag(from_command) == in_process


def _untag(value):
    """Inverse of the canonical tags, so a round-tripped payload compares equal."""
    if isinstance(value, dict) and "__type__" in value:
        if value["__type__"] == "mapping":
            return {str(k): _untag(v) for k, v in value["items"]}
        if value["__type__"] == "sequence":
            return [_untag(v) for v in value["items"]]
    if isinstance(value, dict):
        return {str(k): _untag(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_untag(v) for v in value]
    return value


def test_two_runs_are_byte_identical(store) -> None:
    """No clock, no unordered mapping, no ambient read may leak into the output."""
    _instance, path = store
    command = [
        sys.executable, "-m", "strength_coach.prescribe.core",
        "--db", str(path), "--date", "2024-01-15", "--session-type", "squat",
    ]
    first = subprocess.run(command, capture_output=True, text=True, check=True)
    second = subprocess.run(command, capture_output=True, text=True, check=True)
    assert first.stdout == second.stdout


def test_the_command_matches_the_adapter_build(store) -> None:
    """The document path and the connection path describe the same prescription.

    `build_prescription` gathers a document and calls `build_from_inputs`, so a difference here
    means the command's gathering disagrees with the adapter's.
    """
    instance, _path = store
    direct = build_prescription(
        instance.connection, for_date="2024-01-15", session_type="squat",
    )
    from_document = core.run(
        instance.connection, for_date="2024-01-15", session_type="squat",
    )
    assert from_document == core.prescription_payload(direct)


def test_the_guarded_modules_import_nothing_ambient() -> None:
    """`core`, `inputs` and `canonical` reach no database, no `paths` and no `sqlite3`."""
    root = Path(core.__file__).resolve().parent
    offenders: list[str] = []
    for name in _GUARDED:
        tree = ast.parse((root / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules = [node.module] + [
                    f"{node.module}.{alias.name}" for alias in node.names
                ]
            for module in modules:
                if any(
                    module == banned or module.startswith(banned + ".")
                    for banned in _FORBIDDEN
                ):
                    offenders.append(f"{name}:{node.lineno}: {module}")
    assert offenders == [], "the core reached for an ambient dependency:\n" + "\n".join(
        offenders
    )


# --- gathering completeness ------------------------------------------------

#: Fields that are legitimately empty on this fixture, with the reason.
#:
#: Each entry is a fact about the fixture, not about the gatherer. The list is deliberately
#: short: a field that could be populated here should be, so the test proves gathering rather
#: than proving an exemption.
_EMPTY_BY_DESIGN = {
    # Nothing is recorded in these tables on this fixture.
    "constraints": "no athlete constraint row",
    "e1rm_withdrawals": "no override was withdrawn",
    "volume_exemptions": "no exemption recorded",
    "high_intensity_exposures": "no exposure recorded",
    # The build date has no recorded session, so this is a genuinely empty frame and the
    # "revision" note is correctly absent.
    "same_date_sessions": "no session on the build date",
    # Calibration factors need per-lift history in the window; the fixture is one lift.
    "e1rm_factors": "no calibrated lift in the window",
    # Dwell state is written by workout completion, which this fixture never does.
    "dwell_counts": "no workout has been completed",
    # Choice history is empty for a session type with no completed workout.
    "choice_history": "no completed session of this type before the date",
}


def _is_empty(value) -> bool:
    """Whether a gathered value carries nothing, without relying on its truthiness.

    A pandas frame raises on `bool`, so emptiness is asked of the object rather than coerced.
    """
    if value is None:
        return True
    if hasattr(value, "empty"):
        return bool(value.empty)
    return value == [] or value == {} or value == ()


def test_gathering_fills_every_document_field(store) -> None:
    """Every `ConfigBundle` and `DerivedInputs` field is populated by the gatherers.

    A field added to either document without being gathered would default to empty and the
    build would silently read nothing. That is the drift risk this test exists for: the
    programme cache key will hash `ConfigBundle`, so a document that is read but never gathered
    would reproduce exactly the stale-key bug the key change is meant to fix.
    """
    from dataclasses import fields as dataclass_fields

    from strength_coach.prescribe.inputs import ConfigBundle, DerivedInputs

    instance, _path = store
    document = core.document_for(
        instance.connection, for_date="2024-01-15", session_type="squat",
    )

    empty_bundle = [
        info.name
        for info in dataclass_fields(ConfigBundle)
        if not getattr(document.config, info.name)
    ]
    assert empty_bundle == [], (
        "ConfigBundle fields the gatherer left empty: " + ", ".join(empty_bundle)
    )

    empty_derived = []
    for info in dataclass_fields(DerivedInputs):
        if _is_empty(getattr(document.derived, info.name)) and info.name not in (
            _EMPTY_BY_DESIGN
        ):
            empty_derived.append(info.name)
    assert empty_derived == [], (
        "DerivedInputs fields the gatherer left empty: " + ", ".join(empty_derived)
    )


def test_the_document_view_refuses_to_fall_back_to_a_connection(store) -> None:
    """`DocumentView` has no connection and cannot acquire one.

    The `apply_selection` exception is deliberate; letting the document view fall back to a
    connection would quietly undo the boundary instead of surfacing the gap.
    """
    from strength_coach.prescribe.inputs import SCHEMA_VERSION, PrescriptionInputs
    from strength_coach.prescribe.store_view import DocumentView

    instance, _path = store
    document = core.document_for(
        instance.connection, for_date="2024-01-15", session_type="squat",
    )
    view = DocumentView.from_inputs(document)
    assert view.conn is None

    # Constructing one with a connection is rejected outright.
    with pytest.raises(ValueError, match="must not hold a connection"):
        DocumentView(
            conn=instance.connection,
            for_date=document.for_date,
            config=document.config,
            features=view.features,
            resolver_settings=view.resolver_settings,
            budget=view.budget,
            derived=document.derived,
        )

    # Selection is the one read a document cannot serve, and it says so.
    with pytest.raises(NotImplementedError, match="adapter-only"):
        view.selection(context=None, session_type="squat")

    # And a document build that asks for it is refused before any work happens.
    selecting = PrescriptionInputs(
        schema_version=SCHEMA_VERSION,
        for_date=document.for_date,
        session_type=document.session_type,
        history=document.history,
        profile=document.profile,
        dated=document.dated,
        config=document.config,
        catalogue=document.catalogue,
        derived=document.derived,
        document=None,
        apply_selection=True,
    )
    with pytest.raises(ValueError, match="live rule context"):
        build_from_inputs(selecting)

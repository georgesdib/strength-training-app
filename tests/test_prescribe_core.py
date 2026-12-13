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
from strength_coach.prescribe.engine import build_prescription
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

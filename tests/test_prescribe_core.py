"""Parity and boundary guards for the prescription core.

Three properties, each of which would silently revert if nothing checked it:

1. **Parity.** The command and an in-process build from the same document produce identical
   bytes. They share `core.run`, so this pins the wiring: the command must not add, drop or
   reorder anything on its way to stdout.
2. **Determinism.** Two runs of the same request are byte-identical. A build that read a clock,
   a file or an unordered mapping would fail here.
3. **The import guard.** `core`, `inputs` and `canonical` import no database, no `paths` and no
   `sqlite3`. This is what stops the boundary eroding: the next feature reaches for a
   connection, and the test says no. The same ratchet covers the whole of
   `strength_coach/prescribe` and `strength_coach/features`: a module there names a document
   key through `config_io`, never a config path.

`store_view` is deliberately outside the guard. It is the one module whose job is to delegate
to `strength_coach.store.queries` — the approved decision that keeps one implementation of each
read — so banning that import there would contradict the design rather than protect it.
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

import pandas as pd
import pytest
from conftest import make_training

from strength_coach import settings_profile
from strength_coach.features import deload
from strength_coach.prescribe import core, document, engine
from strength_coach.prescribe.engine import build_from_inputs, build_prescription
from strength_coach.prescribe.inputs import PrescriptionInputsError
from strength_coach.prescribe.store_view import StoreView
from strength_coach.prescribe.validity import validate_prescription_output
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
_GUARDED = ("core.py", "inputs.py", "canonical.py", "document.py")

#: Imports the core may not make.
_FORBIDDEN = ("sqlite3", "strength_coach.store", "strength_coach.utils.paths")

#: Run a saved document in a fresh interpreter with every config read poisoned.
_COLD_REPLAY = '''
import sys
from pathlib import Path
from strength_coach.prescribe import core, document
from strength_coach.prescribe.engine import build_from_inputs
from strength_coach.utils import yaml_files

def forbidden(*_args, **_kwargs):
    raise AssertionError("a replayed document build touched config/")

yaml_files.load_yaml_file = forbidden
_original_read_text = Path.read_text
def read_text(self, *args, **kwargs):
    if "/config/" in str(self):
        raise AssertionError("a replayed document build read " + str(self))
    return _original_read_text(self, *args, **kwargs)
Path.read_text = read_text
doc = document.read(sys.argv[1])
sys.stdout.write(
    core.render(core.prescription_payload(build_from_inputs(doc)), pretty=False)
)
'''


@pytest.fixture(scope="session")
def _store_template(tmp_path_factory):
    """Seeded template DB, copied per test: seeding cost ~2s, copy is milliseconds."""
    path = tmp_path_factory.mktemp("prescribe-core") / "coach.db"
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
    # These tests pin the fixed-template path; the resolver is now on by default. A resolver
    # test turns it back on explicitly through _resolver_document.
    settings_profile.save(
        instance.connection,
        set_values={"resolver.enabled": False},
        effective_from="2000-01-01",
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
    instance.connection.commit()
    instance.close()
    return path


@pytest.fixture()
def store(tmp_path, _store_template):
    path = tmp_path / "coach.db"
    shutil.copy(_store_template, path)
    instance = db.Store(str(path))
    try:
        yield instance, path
    finally:
        instance.close()


def _store_rust_off(store) -> None:
    """The command runs in its own process, which the `python_paths` marker cannot reach."""
    settings_profile.save(
        store[0].connection, set_values={"rust_resolver.enabled": False},
        effective_from="2000-01-01",
    )


@pytest.mark.python_paths
def test_the_command_and_an_in_process_build_agree(store) -> None:
    """The command is the library call plus argv and stdout, nothing else."""
    _store_rust_off(store)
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
    _store_rust_off(store)
    _instance, path = store
    command = [
        sys.executable, "-m", "strength_coach.prescribe.core",
        "--db", str(path), "--date", "2024-01-15", "--session-type", "squat",
    ]
    repository = Path(__file__).resolve().parents[1]
    outputs = []
    for seed in ("0", "1", "2"):
        completed = subprocess.run(
            command, capture_output=True, text=True, check=True,
            cwd=str(repository),
            env={**os.environ, "PYTHONPATH": str(repository), "PYTHONHASHSEED": seed},
        )
        outputs.append(completed.stdout)
    assert len(set(outputs)) == 1


@pytest.mark.python_paths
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




#: Modules that decide a prescription. They may use a view's documents, never config paths.
_BUILD_CORE = (
    "engine.py",
    "evaluator.py",
    "generator.py",
    "resolver.py",
    "store_view.py",
)


def _config_path_imports(source: Path) -> list[tuple[int, str]]:
    """Every import in one module that names `strength_coach.utils.paths`.

    Covers `import strength_coach.utils.paths`, `from strength_coach.utils.paths import x` and
    `from strength_coach.utils import paths` — the form every converted module used to have.
    """
    tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        modules: list[str] = []
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules = [node.module] + [
                f"{node.module}.{alias.name}" for alias in node.names
            ]
        for module in modules:
            if module == "strength_coach.utils.paths" or module.startswith(
                "strength_coach.utils.paths."
            ):
                found.append((node.lineno, module))
    return found


def test_the_build_core_does_not_import_the_config_paths() -> None:
    """Adapters may read config; the modules that decide a prescription may not.

    This is the static ratchet around WP7: a new paths import in the engine, evaluator,
    generator or resolver fails here, while the adapters and the §7 tooling exemptions stay
    explicitly allow-listed by the package-wide guard below.
    """
    root = Path(core.__file__).resolve().parent
    offenders = [
        f"{name}:{line}: {module}"
        for name in _BUILD_CORE
        for line, module in _config_path_imports(root / name)
    ]
    assert offenders == [], "the build core reached for config paths:\n" + "\n".join(
        offenders
    )


#: Modules allowed to import `strength_coach.utils.paths`, relative to the repository root.
#:
#: `config_io` owns the document-key map and is the only production module that may ask where
#: config lives. `gather` and `core_cli` are the machine-reading adapters: they may hold a path
#: when reading is their job, though both now go through the key map. The rest are §7 tooling —
#: admin, shadow and A/B entry points plus the config inventory — which is out of the conversion
#: and is named here so the exemption is visible rather than implied.
_PATHS_ALLOWED = frozenset({
    "strength_coach/utils/config_io.py",
    "strength_coach/prescribe/gather.py",
    "strength_coach/prescribe/core_cli.py",
    "strength_coach/prescribe/resolver_admin.py",
    "strength_coach/prescribe/shadow.py",
    "strength_coach/prescribe/evaluator_ab.py",
    "strength_coach/prescribe/dwell_ab.py",
    "strength_coach/features/config_inventory.py",
})

#: Packages the package-wide guard scans, in the order its offenders are reported.
_GUARDED_PACKAGES = ("prescribe", "features")


def test_no_prescribe_or_feature_module_imports_the_config_paths() -> None:
    """A compute module names a document key; only the adapter knows the layout.

    Every `*.py` under `strength_coach/prescribe` and `strength_coach/features` is scanned.
    A module that imports `strength_coach.utils.paths` outside `_PATHS_ALLOWED` fails here,
    which is what keeps the config layout in one place as the packages grow.
    """
    package = Path(core.__file__).resolve().parents[1]
    offenders: list[str] = []
    for name in _GUARDED_PACKAGES:
        for source in sorted((package / name).glob("*.py")):
            relative = source.relative_to(package.parent).as_posix()
            if relative in _PATHS_ALLOWED:
                continue
            offenders.extend(
                f"{relative}:{line}: {module}"
                for line, module in _config_path_imports(source)
            )
    assert offenders == [], (
        "these modules reached for config paths; name a config_io document key instead:\n"
        + "\n".join(offenders)
    )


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
    # The build date has no recorded session, so this is a genuinely empty frame and the
    # "revision" note is correctly absent.
    "same_date_sessions": "no session on the build date",
    # Dwell state is written by workout completion, which this fixture never does.
    "dwell_counts": "no workout has been completed",
    # Choice history and performed-slot exposure are empty for a session type with no
    # completed workout; the substitution fixture below covers the populated case.
    "choice_history": "no completed session of this type before the date",
    "previous_choices": "no completed workout of this type before the date",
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


@pytest.mark.python_paths
def test_the_document_view_never_falls_back_to_a_connection(store) -> None:
    """`DocumentView` has no connection and cannot acquire one.

    Every read the build needs, selection included, comes from the document; letting the
    view fall back to a connection would quietly undo the boundary.
    """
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

    # Selection is served from the document like every other read.
    rows = view.selection(context=None, session_type="squat")
    assert isinstance(rows, list)

    # And a selecting document builds without a connection or a store argument.
    selecting = replace(document, apply_selection=True)
    assert build_from_inputs(selecting) is not None


# --- resolver history is carried in the document ---------------------------

#: A completed session whose frozen plan names competition squat in the main slot while the
#: athlete actually performed belt squat there. The set attribution is what makes the performed
#: exercise B, not the planned exercise A, the previous-choice exposure. The frozen resolver
#: snapshot is the slot identity a resolver-built plan carries: it is what maps the planned
#: exercise back to its template slot id, and the shaped-template test below depends on it.
_SUBSTITUTION_PLAN = {
    "for_date": "2024-01-08",
    "session_type": "squat",
    "items": [
        {
            "order_index": 0,
            "exercise_id": "box_jump",
            "sets": 3,
            "reps_low": 3,
            "reps_high": 5,
            "load_kg": 100.0,
            "rir_target": 2,
            "essential": False,
        },
        {
            "order_index": 1,
            "exercise_id": "competition_squat",
            "sets": 4,
            "reps_low": 3,
            "reps_high": 5,
            "load_kg": 100.0,
            "rir_target": 2,
            "essential": True,
        },
    ],
    "notes": {
        "resolver": {
            "generated_session": {
                "slots": [
                    {"id": "power", "exercise_id": "box_jump"},
                    {"id": "squat_main", "exercise_id": "competition_squat"},
                ],
            },
        },
    },
}

_HISTORY_ROWS = [
    {"Date": "2024-01-02", "Exercise": "Trap Bar Deadlift", "Weight_Used": "150",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-01-04", "Exercise": "Trap Bar Deadlift", "Weight_Used": "155",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-01-09", "Exercise": "Trap Bar Deadlift", "Weight_Used": "152.5",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-01-11", "Exercise": "Safety Squat Bar", "Weight_Used": "100",
     "RIR": "2", "Reps_Done": "5"},
]


@contextmanager
def _store_with_substitution():
    """A store whose last completed squat session substituted belt squat for competition squat."""
    from strength_coach import workout
    from strength_coach.prescribe import role_quality, templates
    from strength_coach.utils import exercises

    instance = db.Store(":memory:")
    try:
        training = make_training(_HISTORY_ROWS)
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
        # This parity test is on the fixed-template path; resolver mode is now on by default.
        settings_profile.save(
            instance.connection,
            set_values={"resolver.enabled": False},
            effective_from="2000-01-01",
        )
        for exercise_id in exercises.taxonomy().entities:
            repositories.append_exercise_suitability(
                instance.connection,
                exercise_id=exercise_id,
                rated_on="2024-01-01",
                can_do=True,
                will_do=True,
                feels_bad=False,
            )
        started = workout.start(
            instance.connection, for_date="2024-01-08", plan=_SUBSTITUTION_PLAN,
        )
        workout.add_set(
            instance.connection,
            started["workout_id"],
            exercise_id="belt_squat",
            load_kg=120.0,
            reps=5,
            rir=2,
            substitutes_plan_item_index=1,
        )
        workout.end(
            instance.connection, started["workout_id"], session_rpe=7, duration_min=30,
        )
        base = templates.SessionTemplate.load("squat")
        assert role_quality.previous_choices(
            instance.connection,
            session_type="squat",
            before_date="2024-01-15",
            slot_ids=tuple(slot.id for slot in base.slots),
        ) == {1: "belt_squat"}
        yield instance
    finally:
        instance.close()


def test_the_document_view_serves_the_gathered_choice_history() -> None:
    """The document carries the same history reads the live store answers."""
    from strength_coach.prescribe.store_view import DocumentView, StoreView

    with _store_with_substitution() as instance:
        document = core.document_for(
            instance.connection, for_date="2024-01-15", session_type="squat",
        )
        store_view = StoreView.from_connection(instance.connection, "2024-01-15")
        document_view = DocumentView.from_inputs(document)

        expected_history = store_view.choice_history("squat", "2024-01-15")
        # The document freezes the history it carries, so its container is a tuple; the values
        # and order must still match what the live view answers.
        assert tuple(document.derived.choice_history) == tuple(expected_history)
        assert document_view.choice_history("squat", "2024-01-15") == expected_history
        # The performed exercise, not the frozen plan's competition squat, is the exposure.
        assert document.derived.previous_choices == {1: "belt_squat"}
        assert document_view.previous_choices(
            session_type="squat", before_date="2024-01-15",
        ) == {1: "belt_squat"}


def test_a_substituted_session_ranks_equally_from_the_document() -> None:
    """Adapter and document role-quality agree, and the substitution changes the ranking.

    The key acceptance test for carried history: the plan named competition squat, the athlete
    performed belt squat with the plan attribution. The document must carry that performed
    exposure, so the document build's snapshot is present and equal to the adapter's, rather
    than silently neutral.
    """
    from dataclasses import replace as dataclass_replace

    from strength_coach.prescribe import evaluator, role_quality, selection_tax, templates
    from strength_coach.prescribe.evaluator import EvaluationInputs
    from strength_coach.prescribe.store_view import DocumentView, StoreView
    from strength_coach.rules import History
    from strength_coach.utils import exercises as exercises_mod

    with _store_with_substitution() as instance:
        document = core.document_for(
            instance.connection, for_date="2024-01-15", session_type="squat",
        )
        base = templates.SessionTemplate.from_document(
            "squat", document.config.session_types,
        )
        pools = {slot.id: [slot.default_exercise] for slot in base.slots}
        skip = {alt for _g, alts in base.choose_one for alt in alts[1:]}
        assignment = {
            slot.id: slot.default_exercise for slot in base.slots if slot.id not in skip
        }

        adapter = evaluator.evaluate_assignment(
            StoreView.from_connection(instance.connection, "2024-01-15"),
            for_date="2024-01-15",
            base_template=base,
            assignment=assignment,
            candidate_pools=pools,
        )
        taxonomy = exercises_mod.Taxonomy.from_document(
            document.catalogue.taxonomy,
            document.catalogue.overrides.get("taxonomy") or {},
        )
        document_view = dataclass_replace(
            DocumentView.from_inputs(document), taxonomy=taxonomy,
        )
        from_document = evaluator.evaluate_assignment(
            document_view,
            for_date="2024-01-15",
            base_template=base,
            assignment=assignment,
            candidate_pools=pools,
            inputs=EvaluationInputs(config=document.config, derived=document.derived),
            # What the engine hands the resolver for a document build: one enriched history
            # frame, because there is no connection for the rule context to load from.
            history=History(
                sets=document.history.sets, sessions=document.history.sessions
            ),
        )

        # The document build computes a snapshot instead of dropping it when conn is None.
        assert from_document.quality is not None
        assert adapter.quality is not None
        assert from_document.quality.as_dict() == adapter.quality.as_dict()

        # Previous exposure is the performed belt squat: same_pattern (1), not the neutral
        # unrated class (2) that a missing history produces.
        main = next(
            entry for entry in adapter.quality.roles["main"]
            if entry["slot_id"] == "squat_main"
        )
        assert main["exercise_id"] == assignment["squat_main"]
        assert main["classes"]["specificity"] == 1

        no_history = role_quality.snapshot(
            for_date="2024-01-15",
            base=base,
            assignment=assignment,
            prescription=adapter.prescription,
            band_penalty=0,
            intent_penalty=0,
            config=role_quality.RoleQualityConfig.from_document(
                document.config.role_quality
            ),
            tax_config=selection_tax.TaxConfig.from_document(
                document.config.selection_tax
            ),
            entities=taxonomy.entities,
            demands=document.catalogue.demands,
            suitability=document.derived.suitability,
            previous={},
        )
        no_history_main = next(
            entry for entry in no_history.roles["main"]
            if entry["slot_id"] == "squat_main"
        )
        assert no_history_main["classes"]["specificity"] == 2
        assert main["classes"]["specificity"] != no_history_main["classes"]["specificity"]


def test_the_shaped_template_remaps_the_carried_performed_slot() -> None:
    """A pruned template still reads the performed choice by slot identity, not position.

    Minimum-session shaping drops optional slots before the resolver ranks, so the main lift
    moves from configured position 1 to shaped position 0. A document build carries the
    previous-choice map keyed by configured position; read against the shaped template without
    the slot-id remap it looks up position 0, finds nothing and scores the main lift's
    specificity as neutral (2), while the adapter recomputes the map against the shaped
    template and reads the performed belt squat (same pattern, 1).

    The synthetic fixture is not resolver-feasible, so the resolver's dispatch cannot produce
    a full build for this request. The parity is asserted at the seam the resolver calls,
    `evaluate_assignment` with `base_template=pools.template` (see
    `resolver._search_assignments`), which is where role-quality is computed.
    """
    from dataclasses import replace as dataclass_replace

    from strength_coach.prescribe import (
        evaluator,
        minimum_session,
        role_quality,
        selection_tax,
        templates,
    )
    from strength_coach.prescribe.evaluator import EvaluationInputs
    from strength_coach.prescribe.store_view import DocumentView, StoreView
    from strength_coach.rules import History
    from strength_coach.utils import exercises as exercises_mod

    with _store_with_substitution() as instance:
        view = StoreView.from_connection(instance.connection, "2024-01-15")
        document = core.document_for(
            instance.connection, for_date="2024-01-15", session_type="squat",
        )
        configured = templates.SessionTemplate.from_document(
            "squat", document.config.session_types,
        )
        shaped = minimum_session.build_resolver_shape(
            view,
            for_date="2024-01-15",
            session_type="squat",
            target_minutes=30,
            include_main=False,
            accessories_only=False,
        ).template

        # The test only covers the remap if the shapes really disagree: shaping drops the
        # power slot, so the main lift's position moves.
        configured_ids = tuple(slot.id for slot in configured.slots)
        shaped_ids = tuple(slot.id for slot in shaped.slots)
        assert shaped_ids != configured_ids
        assert configured_ids.index("squat_main") == 1
        assert shaped_ids.index("squat_main") == 0
        assert document.derived.template_slot_ids == configured_ids
        # The carried map is keyed by the configured position and the shaped position is
        # empty, which is exactly the neutral read the remap removes.
        assert document.derived.previous_choices == {1: "belt_squat"}
        assert 0 not in document.derived.previous_choices
        # The adapter recomputes it against the shaped template, so its key is the slot id's
        # shaped position.
        assert role_quality.previous_choices(
            instance.connection,
            session_type="squat",
            before_date="2024-01-15",
            slot_ids=shaped_ids,
        ) == {0: "belt_squat"}

        pools = {slot.id: [slot.default_exercise] for slot in shaped.slots}
        assignment = {slot.id: slot.default_exercise for slot in shaped.slots}
        adapter = evaluator.evaluate_assignment(
            view,
            for_date="2024-01-15",
            base_template=shaped,
            assignment=assignment,
            candidate_pools=pools,
        )
        taxonomy = exercises_mod.Taxonomy.from_document(
            document.catalogue.taxonomy,
            document.catalogue.overrides.get("taxonomy") or {},
        )
        document_view = dataclass_replace(
            DocumentView.from_inputs(document), taxonomy=taxonomy,
        )
        from_document = evaluator.evaluate_assignment(
            document_view,
            for_date="2024-01-15",
            base_template=shaped,
            assignment=assignment,
            candidate_pools=pools,
            inputs=EvaluationInputs(config=document.config, derived=document.derived),
            history=History(
                sets=document.history.sets, sessions=document.history.sessions
            ),
        )

        # The shaped path reaches role-quality, and the remap makes it agree with the adapter.
        assert adapter.quality is not None
        assert from_document.quality is not None
        assert from_document.quality.as_dict() == adapter.quality.as_dict()
        assert core.prescription_payload(
            from_document.prescription
        ) == core.prescription_payload(adapter.prescription)
        main = next(
            entry for entry in from_document.quality.roles["main"]
            if entry["slot_id"] == "squat_main"
        )
        assert main["classes"]["specificity"] == 1

        # The same map read without the slot ids is the neutral class, which is what the
        # shaped build did before the remap: the test would fail if the remap were removed.
        unremapped = role_quality.snapshot(
            for_date="2024-01-15",
            base=shaped,
            assignment=assignment,
            prescription=adapter.prescription,
            band_penalty=0,
            intent_penalty=0,
            config=role_quality.RoleQualityConfig.from_document(
                document.config.role_quality
            ),
            tax_config=selection_tax.TaxConfig.from_document(
                document.config.selection_tax
            ),
            entities=taxonomy.entities,
            demands=document.catalogue.demands,
            suitability=document.derived.suitability,
            previous=document.derived.previous_choices,
        )
        unremapped_main = next(
            entry for entry in unremapped.roles["main"]
            if entry["slot_id"] == "squat_main"
        )
        assert unremapped_main["classes"]["specificity"] == 2


@pytest.mark.python_paths
def test_the_document_build_matches_the_adapter_with_substitution_history() -> None:
    """The whole request: the adapter build and the document build agree byte for byte."""
    from strength_coach.prescribe.store_view import StoreView

    with _store_with_substitution() as instance:
        direct = build_prescription(
            instance.connection, for_date="2024-01-15", session_type="squat",
        )
        document = core.document_for(
            instance.connection, for_date="2024-01-15", session_type="squat",
        )
        from_document = build_from_inputs(document)
        assert core.prescription_payload(from_document) == core.prescription_payload(direct)
        # And the document carries the substitution, so the artifact explains its ranking.
        assert document.derived.previous_choices == {1: "belt_squat"}
        assert tuple(document.derived.choice_history) == tuple(
            StoreView.from_connection(
                instance.connection, "2024-01-15",
            ).choice_history("squat", "2024-01-15")
        )
        # The saved bytes keep the mapping, including its integer slot keys, and a replay from
        # those bytes builds the same prescription.
        restored = type(document).from_json(document.to_json())
        assert restored.derived.previous_choices == {1: "belt_squat"}
        assert core.prescription_payload(build_from_inputs(restored)) == (
            core.prescription_payload(direct)
        )


# --- the saved document ----------------------------------------------------


def _gathered_document(store):
    """The document the command gathers, for replay tests."""
    instance, _path = store
    return core.document_for(instance.connection, for_date="2024-01-15", session_type="squat")


def test_result_cache_reuses_a_document_and_replays_calibration_targets(
    store, monkeypatch,
) -> None:
    source = _gathered_document(store)
    calls: list[dict] = []

    def fake_build(view, **kwargs):
        calls.append(kwargs)
        kwargs["pending"].append("target")
        return "prescription"

    monkeypatch.setattr(engine, "_build_on_store", fake_build)
    first_sink: list[str] = []
    second_sink: list[str] = []
    first = build_from_inputs(source, pending=first_sink)
    second = build_from_inputs(source, pending=second_sink)
    assert first is second
    assert first_sink == ["target"]
    assert second_sink == ["target"]
    assert len(calls) == 1

    changed = replace(source, minimum_target_minutes=30)
    assert build_from_inputs(changed, pending=[]) == "prescription"
    assert len(calls) == 2


@pytest.mark.python_paths
def test_result_cache_includes_deload_schedule_and_symptom_state(
    store, monkeypatch,
) -> None:
    """A deload build caches, but a new symptom or schedule row invalidates it.

    The input document does not carry those ledgers/rows, so the cache keys on
    their raw-state digest instead of disabling itself for every presentation.
    """
    instance, _path = store
    source = replace(
        _gathered_document(store),
        deload_context=deload.DeloadContext(
            presentation="issuance", issuance_id="cache-issue-1",
        ),
    )
    view = StoreView.from_connection(instance.connection, "2024-01-15")
    calls: list[dict] = []

    def fake_build(_view, **kwargs):
        calls.append(kwargs)
        return "prescription"

    monkeypatch.setattr(engine, "_build_on_store", fake_build)
    engine.clear_prescription_cache()
    assert build_from_inputs(source, store=view) == "prescription"
    assert build_from_inputs(source, store=view) == "prescription"
    assert len(calls) == 1

    repositories.append_symptom(
        instance.connection,
        logged_on="2024-01-15", timing="pre_session", region="low_back",
        level=1,
    )
    assert build_from_inputs(source, store=view) == "prescription"
    assert len(calls) == 2

    repositories.append_scheduled_deload_postponement(
        instance.connection,
        recorded_on="2024-01-10", postponed_until="2024-02-01",
        operation_id="cache-test-1",
    )
    instance.connection.commit()
    assert build_from_inputs(source, store=view) == "prescription"
    assert len(calls) == 3

    derived = (None, None, {"status": "not_activated"})
    assert build_from_inputs(
        source, store=view, _deload_derived=derived,
    ) == "prescription"
    assert len(calls) == 4
    assert build_from_inputs(
        source, store=view, _deload_derived=derived,
    ) == "prescription"
    assert len(calls) == 4
    assert build_from_inputs(
        source, store=view,
        _deload_derived=(None, None, {"status": "disabled"}),
    ) == "prescription"
    assert len(calls) == 5


def test_build_from_inputs_can_bypass_the_result_cache(store, monkeypatch) -> None:
    """A caller that needs a fresh evaluation can opt out of the process cache."""
    source = _gathered_document(store)
    calls: list[dict] = []

    def fake_build(view, **kwargs):
        calls.append(kwargs)
        return "prescription"

    monkeypatch.setattr(engine, "_build_on_store", fake_build)
    assert build_from_inputs(source, use_cache=False) == "prescription"
    assert build_from_inputs(source, use_cache=False) == "prescription"
    assert len(calls) == 2


def test_result_cache_reuses_selection_builds(store, monkeypatch) -> None:
    source = replace(
        _gathered_document(store),
        apply_selection=True,
        selection_confirmed=True,
    )
    calls = []

    def fake_build(_view, **kwargs):
        calls.append(kwargs)
        return "prescription"

    monkeypatch.setattr(engine, "_build_on_store", fake_build)
    assert build_from_inputs(source) == "prescription"
    assert build_from_inputs(source) == "prescription"
    assert len(calls) == 1
    # Selection options are part of the cache identity too.
    assert build_from_inputs(replace(source, selection_confirmed=False)) == "prescription"
    assert len(calls) == 2


@pytest.mark.python_paths
def test_the_saved_document_round_trips_to_the_same_prescription(store) -> None:
    """A document parsed from its own bytes builds the same prescription."""
    source = _gathered_document(store)
    restored = document.loads(document.dumps(source))
    expected = core.prescription_payload(build_from_inputs(source))
    assert core.prescription_payload(build_from_inputs(restored)) == expected
    assert restored.fingerprint() == source.fingerprint()


@pytest.mark.python_paths
def test_a_selecting_document_matches_the_live_adapter(store) -> None:
    """`apply_selection` runs from the document with the same result as the adapter."""
    instance, _path = store
    source = replace(
        _gathered_document(store),
        apply_selection=True,
        selection_confirmed=True,
    )
    adapter = build_prescription(
        instance.connection,
        for_date=source.for_date,
        session_type=source.session_type,
        apply_selection=True,
        selection_confirmed=True,
    )
    engine.clear_prescription_cache()
    from_document = build_from_inputs(source)
    assert core.prescription_payload(from_document) == core.prescription_payload(adapter)
    assert from_document.notes["selection"]["requested"] is True


def test_a_selecting_document_reads_its_own_suitability(store) -> None:
    """The selector follows the document's suitability, not the live store or process files."""
    from strength_coach.prescribe import selection
    from strength_coach.prescribe.store_view import DocumentView

    instance, _path = store
    source = core.document_for(
        instance.connection, for_date="2024-01-15", session_type="hinge",
    )

    def pull_slot(doc):
        view = DocumentView.from_inputs(doc)
        rows = selection.select_from_store(
            view, None, "hinge", include_different=True,
        )
        return next(row for row in rows if row.slot_id == "accessory_pull_up")

    assert "lat_pulldown" in {row.exercise_id for row in pull_slot(source).candidates}
    rating = {**source.derived.suitability["lat_pulldown"], "can_do": False}
    mutated = replace(
        source,
        derived=replace(
            source.derived,
            suitability={
                **source.derived.suitability, "lat_pulldown": rating,
            },
        ),
    )
    assert "lat_pulldown" not in {
        row.exercise_id for row in pull_slot(mutated).candidates
    }


@pytest.mark.python_paths
@pytest.mark.slow  # full-build/seed duplicate; release lane
def test_a_selecting_document_build_reads_no_config_in_a_cold_process(
    store, tmp_path,
) -> None:
    """The selector resolves its config and dated facts from the document too."""
    source = replace(
        _gathered_document(store),
        apply_selection=True,
        selection_confirmed=True,
    )
    saved = tmp_path / "selecting-document.json"
    document.write(saved, source)
    repository = Path(__file__).resolve().parents[1]
    completed = subprocess.run(
        [sys.executable, "-c", _COLD_REPLAY, str(saved)],
        capture_output=True,
        text=True,
        cwd=str(repository),
        env={**os.environ, "PYTHONPATH": str(repository)},
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip()

@pytest.mark.python_paths
def test_a_document_build_emits_json_safe_notes(store) -> None:
    """A frozen document container must not leak into the stored plan.

    `notes["recovery_guard"]` is computed from the document's guard report. A
    `MappingProxyType` there made `workout.start`'s `json.dumps` raise; a JSON default that
    stringifies unknown objects would instead have stored a repr.
    """
    import json
    from types import MappingProxyType

    source = _gathered_document(store)
    payload = core.prescription_payload(build_from_inputs(source))
    json.dumps(payload)
    guard = payload["notes"]["recovery_guard"]
    assert isinstance(guard, dict)
    assert not isinstance(guard, MappingProxyType)


def test_the_saved_document_keeps_mapping_order_and_container_kind(store) -> None:
    """Order and kind are input, not incidental: the fingerprint would not catch a reorder."""
    source = _gathered_document(store)
    restored = document.loads(document.dumps(source))
    assert list(restored.profile.values) == list(source.profile.values)
    assert list(restored.config.thresholds) == list(source.config.thresholds)
    assert list(restored.catalogue.taxonomy) == list(source.catalogue.taxonomy)
    assert isinstance(restored.profile.values, MappingProxyType)
    assert isinstance(restored.projected_items, tuple)


def test_the_saved_document_keeps_frame_fidelity(store) -> None:
    """Dtypes, index and missing-value kinds survive, not just the values."""
    source = _gathered_document(store)
    restored = document.loads(document.dumps(source))
    assert list(restored.history.sets.dtypes) == list(source.history.sets.dtypes)
    pd.testing.assert_frame_equal(source.history.sets, restored.history.sets)
    pd.testing.assert_frame_equal(source.history.sessions, restored.history.sessions)
    pd.testing.assert_frame_equal(
        source.derived.same_date_sessions, restored.derived.same_date_sessions
    )


def test_the_saved_document_is_deterministic(store) -> None:
    """Two dumps of one document are byte-identical."""
    source = _gathered_document(store)
    assert document.dumps(source) == document.dumps(source)


def test_a_rule_document_round_trips(store) -> None:
    """The optional rule document is part of the input and survives too."""
    from dataclasses import replace

    from strength_coach.rules import loader

    rule_document = loader.load_document()
    source = replace(_gathered_document(store), document=rule_document)
    restored = document.loads(document.dumps(source))
    assert restored.fingerprint() == source.fingerprint()
    assert restored.document.path == rule_document.path


def test_a_future_format_version_is_rejected(store) -> None:
    """An unknown envelope version is rejected rather than guessed."""
    envelope = json.loads(document.dumps(_gathered_document(store)))
    envelope["format_version"] = document.DOCUMENT_FORMAT_VERSION + 1
    with pytest.raises(document.DocumentError):
        document.loads(json.dumps(envelope))


def test_a_foreign_format_is_rejected(store) -> None:
    """A JSON file that is not a prescription document is refused."""
    envelope = json.loads(document.dumps(_gathered_document(store)))
    envelope["format"] = "something-else"
    with pytest.raises(document.DocumentError):
        document.loads(json.dumps(envelope))


def test_an_unknown_schema_is_rejected(store) -> None:
    """A future input schema is rejected by the document's own validation."""
    envelope = json.loads(document.dumps(_gathered_document(store)))
    _set_schema_version(envelope["document"], "prescription-inputs-v99")
    with pytest.raises(PrescriptionInputsError):
        document.loads(json.dumps(envelope))


def _set_schema_version(encoded: dict, version: str) -> None:
    """Rewrite the schema version inside an encoded dataclass body."""
    if encoded.get("$") != "dataclass":
        raise AssertionError("document body is not a dataclass")
    for pair in encoded["fields"]:
        if pair[0] == "schema_version":
            pair[1] = version
            return
    raise AssertionError("document has no schema_version")


@pytest.mark.python_paths
@pytest.mark.slow  # full-build/seed duplicate; release lane
def test_the_command_saves_and_replays_the_same_document(store, tmp_path) -> None:
    """`--save-document` then `--replay` reproduces the gathered build byte for byte."""
    _store_rust_off(store)
    _instance, path = store
    saved = tmp_path / "inputs.json"
    gathered = subprocess.run(
        [
            sys.executable, "-m", "strength_coach.prescribe.core",
            "--db", str(path), "--date", "2024-01-15", "--session-type", "squat",
            "--save-document", str(saved),
        ],
        capture_output=True, text=True, check=True,
    )
    replayed = subprocess.run(
        [sys.executable, "-m", "strength_coach.prescribe.core", "--replay", str(saved)],
        capture_output=True, text=True, check=True,
    )
    assert replayed.stdout == gathered.stdout
    assert document.read(saved).fingerprint() == _gathered_document(store).fingerprint()


def test_replay_refuses_a_database_flag(store, tmp_path) -> None:
    """Replay mode will not silently ignore a database argument."""
    _instance, path = store
    saved = tmp_path / "inputs.json"
    saved.write_text(document.dumps(_gathered_document(store)), encoding="utf-8")
    completed = subprocess.run(
        [
            sys.executable, "-m", "strength_coach.prescribe.core",
            "--replay", str(saved), "--db", str(path),
        ],
        capture_output=True, text=True,
    )
    assert completed.returncode != 0
    assert "cannot be combined" in completed.stderr


def test_the_previous_schema_version_is_rejected(store) -> None:
    """v8 documents are refused by v9, not silently coerced.

    The derived block gained the configured template's slot identity alongside the carried
    performed-slot map, so a v8 document cannot be read as if it carried it: its map would be
    keyed by position with no way to remap it onto a shaped template.
    """
    envelope = json.loads(document.dumps(_gathered_document(store)))
    _set_schema_version(envelope["document"], "prescription-inputs-v8")
    with pytest.raises(PrescriptionInputsError):
        document.loads(json.dumps(envelope))


@pytest.mark.python_paths
def test_mutating_an_injected_document_changes_the_prescription(store) -> None:
    """The parsed document is actually consulted, not a decorative copy of the disk config.

    The two mutations are inputs the fixed-template build reads. Fields the build does not
    reach on this path are covered by the cold guard instead; an allow-list here would hide a
    wrong-document wiring rather than expose it.
    """
    source = _gathered_document(store)
    baseline = core.prescription_payload(build_from_inputs(source))
    restored = document.loads(document.dumps(source))

    stress = replace(
        restored,
        config=replace(
            restored.config,
            stress={**dict(restored.config.stress), "window_days": 1},
        ),
    )
    assert core.prescription_payload(build_from_inputs(stress)) != baseline

    template_text = restored.config.session_types
    changed_text = template_text.replace("sets: 3", "sets: 5", 1)
    assert changed_text != template_text
    template = replace(
        restored, config=replace(restored.config, session_types=changed_text)
    )
    assert core.prescription_payload(build_from_inputs(template)) != baseline


@pytest.mark.python_paths
@pytest.mark.slow  # full-build/seed duplicate; release lane
def test_a_saved_document_replays_in_a_cold_process_without_config(store, tmp_path) -> None:
    """The acceptance test: a saved document, a fresh interpreter, no config reads.

    The child patches both the YAML loader and Path.read_text, so a read that bypassed
    yaml_files (the injury document did) still fails. A warm in-process test could hide the
    read behind a cache; this process cannot.
    """
    source = _gathered_document(store)
    saved = tmp_path / "document.json"
    document.write(saved, source)
    expected = core.render(
        core.prescription_payload(build_from_inputs(source)), pretty=False
    )
    repository = Path(__file__).resolve().parents[1]
    completed = subprocess.run(
        [sys.executable, "-c", _COLD_REPLAY, str(saved)],
        capture_output=True,
        text=True,
        cwd=str(repository),
        env={**os.environ, "PYTHONPATH": str(repository)},
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == expected
    restored = document.loads(saved.read_text(encoding="utf-8"))
    pd.testing.assert_frame_equal(source.history.sets, restored.history.sets)
    pd.testing.assert_frame_equal(source.history.sessions, restored.history.sessions)


_RESOLVER_COLD_REPLAY = '''
import sys
from pathlib import Path
from strength_coach.prescribe import core, document
from strength_coach.prescribe.engine import build_from_inputs
from strength_coach.utils import yaml_files

def forbidden(*_args, **_kwargs):
    raise AssertionError("a replayed resolver build touched config/")

yaml_files.load_yaml_file = forbidden
_original_read_text = Path.read_text
def read_text(self, *args, **kwargs):
    if "/config/" in str(self):
        raise AssertionError("a replayed resolver build read " + str(self))
    return _original_read_text(self, *args, **kwargs)
Path.read_text = read_text
doc = document.read(sys.argv[1])
try:
    build_from_inputs(doc)
except Exception as exc:
    print(type(exc).__name__ + ": " + str(exc))
else:
    print("BUILT")
'''


def _resolver_document(store):
    """The gathered document with resolver mode turned on."""
    source = _gathered_document(store)
    values = {**dict(source.profile.values), "resolver.enabled": True}
    return replace(
        source, profile=replace(source.profile, values=values), use_resolver=True
    )


def _document_with_pattern(store, exercise_id: str, pattern: str):
    """A resolver document whose catalogue gives `exercise_id` a deliberate pattern.

    The pattern is not the process taxonomy's, so the fallback note proves which taxonomy it
    read: the one carried by the document, not the singleton loaded from `config/`.
    """
    source = _resolver_document(store)
    raw = dict(source.catalogue.taxonomy)
    entities = {key: dict(value) for key, value in (raw.get("entities") or {}).items()}
    entities[exercise_id] = {**(entities.get(exercise_id) or {}), "pattern": pattern}
    raw["entities"] = entities
    # A field-wise override would beat the base pattern, so drop the one for this exercise:
    # the point is a document taxonomy that disagrees with the process singleton.
    overrides = dict(source.catalogue.overrides)
    taxonomy_overrides = dict(overrides.get("taxonomy") or {})
    override_entities = {
        key: value for key, value in (taxonomy_overrides.get("entities") or {}).items()
        if key != exercise_id
    }
    taxonomy_overrides["entities"] = override_entities
    overrides["taxonomy"] = taxonomy_overrides
    # Membership is derived from pattern + session_roles, so add the mutated
    # pattern to the collections this exercise derived into; membership itself
    # is unchanged (no other exercise carries that pattern with those roles).
    original = entities.get(exercise_id) or {}
    collections = {}
    for name, spec in (source.config.collections.get("collections") or {}).items():
        spec = dict(spec)
        if spec.get("role") in (original.get("session_roles") or []):
            patterns = list(spec.get("patterns") or [])
            if pattern not in patterns:
                spec["patterns"] = [*patterns, pattern]
        collections[name] = spec
    config = replace(
        source.config,
        collections={**dict(source.config.collections), "collections": collections},
    )
    return replace(
        source,
        config=config,
        catalogue=replace(source.catalogue, taxonomy=raw, overrides=overrides),
    )


@pytest.mark.python_paths
def test_a_resolver_document_parses_the_policy_once(store, monkeypatch) -> None:
    """One policy per build: the evaluator must not re-parse it per candidate."""
    from strength_coach.prescribe import resolver_policy
    from strength_coach.prescribe.resolver import ResolverBuildError

    calls: list[str] = []
    original = resolver_policy.ResolverPolicy.from_text

    def counted(cls, body, **kwargs):
        calls.append(body)
        return original(body, **kwargs)

    monkeypatch.setattr(
        resolver_policy.ResolverPolicy, "from_text", classmethod(counted)
    )
    source = _resolver_document(store)
    with pytest.raises(ResolverBuildError):
        build_from_inputs(source)
    assert len(calls) == 1


@pytest.mark.python_paths
@pytest.mark.slow  # full-build/seed duplicate; release lane
def test_a_resolver_document_build_reads_no_config_in_a_cold_process(
    store, tmp_path
) -> None:
    """The resolver path, not just the fixed-template path, replays without config reads.

    The synthetic fixture is not resolver-feasible, so the child is expected to stop at
    ResolverBuildError. What matters is that it gets there with every read poisoned; a
    fall-through to any config file fails the child with an AssertionError instead.
    """
    from strength_coach.prescribe.resolver import ResolverBuildError

    source = _resolver_document(store)
    with pytest.raises(ResolverBuildError) as raised:
        build_from_inputs(source)
    assert "no feasible assignment" in str(raised.value)

    saved = tmp_path / "resolver-document.json"
    document.write(saved, source)
    repository = Path(__file__).resolve().parents[1]
    completed = subprocess.run(
        [sys.executable, "-c", _RESOLVER_COLD_REPLAY, str(saved)],
        capture_output=True,
        text=True,
        cwd=str(repository),
        env={**os.environ, "PYTHONPATH": str(repository)},
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.startswith("ResolverBuildError:")
    assert "no feasible assignment" in completed.stdout
    assert "touched config" not in completed.stdout
    assert "touched config" not in completed.stderr


_ACCESSORY_COLD_REPLAY = '''
import json
import sys
from pathlib import Path
from types import SimpleNamespace

from strength_coach.prescribe import core, document, resolver
from strength_coach.prescribe.engine import build_from_inputs
from strength_coach.prescribe.models import Prescription
from strength_coach.prescribe.resolver import ResolverBuildError
from strength_coach.utils import yaml_files


def forbidden(*_args, **_kwargs):
    raise AssertionError("a replayed accessory build touched config/")


yaml_files.load_yaml_file = forbidden
_original_read_text = Path.read_text


def read_text(self, *args, **kwargs):
    if "/config/" in str(self):
        raise AssertionError("a replayed accessory build read " + str(self))
    return _original_read_text(self, *args, **kwargs)


Path.read_text = read_text


def build_resolved(conn, *, for_date, session_type, inputs, store, **_kwargs):
    if session_type != "accessory":
        raise ResolverBuildError(
            "pool_generation", "no eligible main lift",
            details={"no_main_lift": True, "session_type": session_type},
        )
    return SimpleNamespace(
        prescription=Prescription(
            for_date=for_date, session_type=session_type, fallback_level="none",
            rule_document_version="test", items=(),
        )
    )


resolver.build_resolved = build_resolved
doc = document.read(sys.argv[1])
payload = core.prescription_payload(build_from_inputs(doc))
sys.stdout.write(core.render(payload, pretty=True))
'''


@pytest.mark.python_paths
def test_the_accessory_fallback_replays_in_a_cold_process(store, tmp_path) -> None:
    """The no-main-lift fallback builds from the document with every file read poisoned.

    This is the case the fixed-template cold test cannot reach: the resolver raises
    `no_main_lift`, the engine falls back to an accessory-only session, and the omission note
    is built from the document's taxonomy. A fall-through to the process taxonomy would try
    to load `config/` in the fresh interpreter and fail the child.
    """
    source = _document_with_pattern(store, "ssb_squat", "core_flexion")
    from strength_coach.utils.exercises import Taxonomy

    injected = Taxonomy.from_document(
        source.catalogue.taxonomy, source.catalogue.overrides.get("taxonomy") or {}
    )
    assert injected.entities["ssb_squat"]["pattern"] == "core_flexion"
    saved = tmp_path / "accessory-document.json"
    document.write(saved, source)
    repository = Path(__file__).resolve().parents[1]
    completed = subprocess.run(
        [sys.executable, "-c", _ACCESSORY_COLD_REPLAY, str(saved)],
        capture_output=True,
        text=True,
        cwd=str(repository),
        env={**os.environ, "PYTHONPATH": str(repository)},
    )
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    note = payload["notes"]["injury_modified"]
    assert note["fallback"] == "accessory_only"
    assert note["omitted_required_patterns"] == ["core_flexion"]
    assert "touched config" not in completed.stderr


@pytest.mark.python_paths
def test_a_resolver_document_round_trips_a_feasible_assignment(store, monkeypatch) -> None:
    """A document round-trip preserves a resolver-chosen prescription end to end."""
    from types import MappingProxyType

    from strength_coach.prescribe import generator, resolver_policy, templates

    policy = resolver_policy.ResolverPolicy.load()
    permissive = replace(
        policy,
        required_patterns=MappingProxyType(
            {session: () for session in templates.SESSION_TYPES}
        ),
    )
    monkeypatch.setattr(
        resolver_policy.ResolverPolicy,
        "from_text",
        classmethod(lambda cls, body, **kwargs: permissive),
    )
    base = templates.SessionTemplate.load("squat")
    slots = tuple(
        slot for slot in base.slots if slot.id in {"power", "squat_main"}
    )
    pools = generator.CandidatePools(
        template=base.pruned({slot.id for slot in slots}),
        pools={"power": ("box_jump",), "squat_main": ("ssb_squat",)},
        main_slot=next(slot for slot in slots if slot.id == "squat_main"),
        policy_digest="p" * 64,
        catalogue_digest="c" * 64,
    )
    monkeypatch.setattr(generator, "candidate_pools", lambda *args, **kwargs: pools)

    source = _resolver_document(store)
    expected = core.prescription_payload(build_from_inputs(source))
    assert expected["items"]
    restored = document.loads(document.dumps(source))
    assert core.prescription_payload(build_from_inputs(restored)) == expected




@pytest.mark.slow  # full-build/seed duplicate; release lane
def test_a_partial_document_never_falls_back_to_config_files(store, monkeypatch) -> None:
    """An empty field in a document must fail loudly or use the document, never read disk.

    Slice B-lite: every config fallback is now a None-check, so an empty mapping or string is
    treated as supplied data. Poisoning the readers proves the sites do not reach the file.
    """
    from dataclasses import fields as dataclass_fields

    from strength_coach.utils import config_io, yaml_files

    source = _gathered_document(store)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("a partial document build read config")

    for name in ("load_yaml", "load_optional_yaml", "read_text", "read_bytes"):
        monkeypatch.setattr(config_io, name, forbidden)
    monkeypatch.setattr(yaml_files, "load_yaml_file", forbidden)

    failures: list[str] = []
    for info in dataclass_fields(type(source.config)):
        if not info.init:
            continue
        current = getattr(source.config, info.name)
        empty = "" if isinstance(current, str) else {}
        candidate = replace(
            source, config=replace(source.config, **{info.name: empty})
        )
        try:
            build_from_inputs(candidate)
        except AssertionError as exc:
            failures.append(f"{info.name}: {exc}")
        except Exception:
            pass
    assert failures == [], "partial documents fell back to files:\n" + "\n".join(
        failures
    )


#: Configuration entry points a document build must never use. Slice B converted the call
#: sites that sit on the build path; load() remains only for adapter and tooling callers.
_DOCUMENT_LOADERS = (
    "prescribe.config.Thresholds",
    "prescribe.minimum_session.MinimumSessionConfig",
    "prescribe.resolver_policy.ResolverPolicy",
    "prescribe.role_quality.RoleQualityConfig",
    "prescribe.schemes.Schemes",
    "prescribe.selection.ComparisonConfig",
    "prescribe.selection.SelectionConfig",
    "prescribe.selection_tax.TaxConfig",
    "prescribe.technique_throttle.TechniqueThrottleConfig",
    "prescribe.templates.SessionTemplate",
    "prescribe.undulation.Undulation",
    "prescribe.warmup.WarmupConfig",
    "features.deload.DeloadConfig",
    "features.e1rm_decay.DecayConfig",
    "features.exposure.ExposureConfig",
    "features.fatigue_fitness.ModelConfig",
    "features.recovery_guard.RecoveryGuardConfig",
    "features.injury_preference.InjuryPreferenceConfig",
    "features.injury_signal.InjuryConfig",
    "features.recent_stress.StressConfig",
    "features.volume.VolumeConfig",
)


def _document_loader_classes() -> list[type]:
    """Resolve the loader classes by name so a rename fails here rather than silently passing."""
    import importlib

    from strength_coach.prescribe import volume_budget

    classes = [volume_budget.BudgetConfig]
    for dotted in _DOCUMENT_LOADERS:
        package, module, name = dotted.split(".", 2)
        root = (
            "strength_coach.prescribe"
            if package == "prescribe" else "strength_coach.features"
        )
        classes.append(getattr(importlib.import_module(f"{root}.{module}"), name))
    return classes


@pytest.mark.slow  # full-build/seed duplicate; release lane
def test_a_full_document_build_calls_no_config_file_loader(store, monkeypatch) -> None:
    """Slice B: with every field present, no site on the build path may read config.

    The WP2 and WP5 ratchets stub three loaders and one branch. This one stubs the readers
    *and* every configuration entry point, then builds the full option matrix — plain,
    minimum session, technique throttle, structured top set and projected items — for all
    four session types. A reachable fallback fails as an AssertionError naming the class, so
    an incomplete conversion is reported instead of silently reading the shipped files.
    """
    from strength_coach.prescribe import templates
    from strength_coach.utils import config_io, exercises, yaml_files

    instance, _path = store
    documents = {
        session_type: core.document_for(
            instance.connection, for_date="2024-01-15", session_type=session_type,
        )
        for session_type in templates.SESSION_TYPES
    }

    def forbidden(*_args, **_kwargs):
        raise AssertionError("a document build read a config document")

    for name in ("load_yaml", "load_optional_yaml", "read_text", "read_bytes"):
        monkeypatch.setattr(config_io, name, forbidden)
    monkeypatch.setattr(yaml_files, "load_yaml_file", forbidden)
    monkeypatch.setattr(exercises, "taxonomy", forbidden)

    for config_type in _document_loader_classes():
        monkeypatch.setattr(config_type, "load", staticmethod(forbidden))

    options = {
        "plain": {},
        "minimum-session": {
            "minimum_session": True, "minimum_target_minutes": 30,
        },
        "technique-throttle": {
            "technique_throttle": True, "technique_throttle_pattern": "squat",
        },
        "top-set-preferred": {"top_set_intent": "preferred"},
        "top-set-required": {"top_set_intent": "required"},
        "projected": {
            "drop_confirmed": True,
            "projected_items": ({"exercise_id": "safety_squat_bar"},),
            "projected_sessions": 3,
        },
    }

    failures: list[str] = []
    guard_failures: list[str] = []
    for session_type, gathered in documents.items():
        for label, option in options.items():
            optioned = replace(gathered, **option)
            try:
                prescription = build_from_inputs(optioned)
            except AssertionError as exc:
                failures.append(f"{session_type}/{label}: {exc}")
            except Exception:
                continue
            issues = validate_prescription_output(optioned, prescription)
            if issues != tuple(prescription.issues):
                guard_failures.append(f"{session_type}/{label}: {issues!r}")
    assert failures == [], "document builds fell back to config files:\n" + "\n".join(
        failures
    )
    assert guard_failures == [], (
        "the validity guard disagreed with document builds:\n"
        + "\n".join(guard_failures)
    )


def test_the_document_view_serves_training_days(store) -> None:
    """The schedule reads occurred_on; the document view must not invent a date key."""
    from strength_coach.prescribe.store_view import DocumentView

    source = _gathered_document(store)
    view = DocumentView.from_inputs(source)
    days = view.training_days()
    assert days
    assert all("occurred_on" in day for day in days)


@pytest.mark.python_paths
def test_the_validity_guard_matches_a_document_build(store) -> None:
    """The guard is not a second opinion invented after the fact: it agrees with the build."""
    source = _gathered_document(store)
    prescription = build_from_inputs(source)
    assert validate_prescription_output(source, prescription) == prescription.issues


@pytest.mark.python_paths
def test_the_validity_guard_rejects_tampered_plans(store) -> None:
    """Each independent check catches a plan the build could not have emitted unchanged."""
    source = _gathered_document(store)
    prescription = build_from_inputs(source)
    item = next(i for i in prescription.items if i.exercise_id == "ssb_squat")

    def with_item(changed):
        return replace(
            prescription,
            items=tuple(changed if current is item else current for current in prescription.items),
        )

    bad_load = with_item(replace(
        item, load_kg=(item.load_kg or 0.0) + item.rounding_increment_kg / 2,
    ))
    issues = validate_prescription_output(source, bad_load)
    assert any(issue.startswith("LOAD_NOT_EXECUTABLE:ssb_squat") for issue in issues), issues

    unknown = with_item(replace(item, exercise_id="not_a_real_exercise"))
    issues = validate_prescription_output(source, unknown)
    assert any(issue.startswith("UNKNOWN_EXERCISE:not_a_real_exercise") for issue in issues), issues

    bad_rir = with_item(replace(item, rir_target=9))
    issues = validate_prescription_output(source, bad_rir)
    assert any(issue.startswith("RIR_OUTSIDE_WINDOW:ssb_squat") for issue in issues), issues

    bad_order = with_item(replace(item, order_index=99))
    issues = validate_prescription_output(source, bad_order)
    assert "ORDER_INDEX_NOT_POSITIONAL" in issues, issues

    renamed = replace(prescription, session_type="hinge")
    issues = validate_prescription_output(source, renamed)
    assert "SESSION_TYPE_MISMATCH:squat->hinge" in issues, issues

    wrong_date = replace(prescription, for_date="2024-01-16")
    issues = validate_prescription_output(source, wrong_date)
    assert "FOR_DATE_MISMATCH:2024-01-15->2024-01-16" in issues, issues

    foreign = with_item(replace(item, exercise_id="trap_bar_deadlift"))
    issues = validate_prescription_output(source, foreign)
    assert any(
        issue.startswith("TEMPLATE_EXERCISE_MISMATCH:trap_bar_deadlift") for issue in issues
    ), issues

    swapped_items = tuple(reversed(prescription.items[:2])) + prescription.items[2:]
    issues = validate_prescription_output(source, replace(prescription, items=swapped_items))
    assert any(issue.startswith("TEMPLATE_ORDER_MISMATCH:") for issue in issues), issues

    heavy_items = tuple(
        replace(
            current, sets=100, load_kg=100.0, load_basis="e1rm",
            unknown_load_reason=None,
        )
        for current in prescription.items
    )
    issues = validate_prescription_output(source, replace(prescription, items=heavy_items))
    assert any(issue.startswith("SESSION_TIME_OVER_TARGET:") for issue in issues), issues


@pytest.mark.python_paths
def test_the_validity_guard_rechecks_stored_constraints(store) -> None:
    """A constrained document rejects a plan that prescribes the vetoed exercise."""
    prescription = build_from_inputs(_gathered_document(store))
    instance, _path = store
    repositories.append_athlete_constraint(
        instance.connection, kind="contraindication", region="knee",
        severity="hard_exclude", forbidden_exercises=["ssb_squat"], since="2024-01-01",
    )
    constrained = _gathered_document(store)
    issues = validate_prescription_output(constrained, prescription)
    assert any(issue.startswith("CONSTRAINT_VETO:ssb_squat:") for issue in issues), issues


@pytest.mark.python_paths
def test_the_validity_guard_requires_resolver_pattern_coverage(store) -> None:
    """A resolver assignment that omits required patterns is not a valid session."""
    source = _gathered_document(store)
    prescription = build_from_inputs(source)
    item = next(i for i in prescription.items if i.exercise_id == "ssb_squat")
    notes = dict(prescription.notes)
    notes["resolver"] = {
        "assignment": {"squat_main": "ssb_squat"},
        "assignment_order": [["squat_main", "ssb_squat"]],
        "candidate_pools": {"squat_main": ["ssb_squat"]},
    }
    tampered = replace(
        prescription,
        items=(replace(item, order_index=0),),
        notes=notes,
    )
    issues = validate_prescription_output(source, tampered)
    assert any(issue.startswith("REQUIRED_PATTERN_MISSING:") for issue in issues), issues


@pytest.mark.python_paths
def test_the_validity_guard_checks_the_accessory_set_cap(store) -> None:
    """An accessory-only session may not exceed the configured accessory set cap."""
    source = _gathered_document(store)
    prescription = build_from_inputs(source)
    item = next(i for i in prescription.items if not i.essential)
    tampered = replace(
        prescription,
        session_type="accessory",
        items=tuple(
            replace(current, sets=9) if current is item else current
            for current in prescription.items
        ),
    )
    issues = validate_prescription_output(source, tampered)
    assert any(
        issue.startswith(f"ACCESSORY_SETS_OVER_CAP:{item.exercise_id}:") for issue in issues
    ), issues


@pytest.mark.python_paths
def test_decision_payload_is_structured_and_separate_from_prose(store) -> None:
    """The structured decision record excludes display prose and is JSON-safe."""
    from strength_coach.prescribe.decisions import (
        DECISION_SCHEMA_VERSION,
        decision_payload,
    )

    source = _gathered_document(store)
    prescription = build_from_inputs(source)
    decisions = decision_payload(prescription)
    assert decisions == prescription.decisions
    assert decisions["schema_version"] == DECISION_SCHEMA_VERSION
    assert decisions["session"]["for_date"] == prescription.for_date
    assert decisions["issues"] == list(prescription.issues)
    assert [item["exercise_id"] for item in decisions["items"]] == [
        item.exercise_id for item in prescription.items
    ]
    assert "warnings" not in decisions
    prose_keys = {"reason", "note", "summary", "disclaimer", "message", "upgrade"}

    def assert_no_prose(value):
        if isinstance(value, dict):
            assert not (prose_keys & set(value)), value
            for child in value.values():
                assert_no_prose(child)
        elif isinstance(value, list):
            for child in value:
                assert_no_prose(child)

    assert_no_prose(decisions)
    assert json.loads(json.dumps(decisions, sort_keys=True, allow_nan=False)) == decisions


def test_build_errors_carry_stable_codes() -> None:
    """Every build-facing error exposes a code that is safe to branch on."""
    from strength_coach.prescribe import errors, resolver
    from strength_coach.prescribe.beam import BeamError
    from strength_coach.prescribe.document import DocumentError
    from strength_coach.prescribe.generated import SnapshotError
    from strength_coach.prescribe.generator import GenerationError
    from strength_coach.prescribe.inputs import PrescriptionInputsError
    from strength_coach.prescribe.schemes import SchemeError
    from strength_coach.prescribe.templates import TemplateError
    from strength_coach.prescribe.time_fit import SessionTargetRequired
    from strength_coach.prescribe.undulation import UndulationError
    from strength_coach.rules.loader import RuleDocumentError
    from strength_coach.rules.policy import UnresolvedReference

    cases = [
        (DocumentError("x"), "input.document"),
        (PrescriptionInputsError("x"), "input.invalid"),
        (TemplateError("x"), "config.template"),
        (SessionTargetRequired("2024-01-15"), "input.session_target"),
        (UndulationError("x"), "config.undulation"),
        (SchemeError("x"), "config.schemes"),
        (GenerationError("x"), "pool_generation"),
        (BeamError("x"), "assignment_search"),
        (SnapshotError("x"), "final_integrity"),
        (RuleDocumentError("x"), "config.rule_document"),
        (UnresolvedReference("x"), "rules.evidence"),
    ]
    for exc, expected in cases:
        assert exc.code == expected
        assert errors.error_code(exc) == expected
        assert errors.error_payload(exc) == {"code": expected, "message": str(exc)}
    assert errors.error_code(ValueError("unclassified")) == errors.INTERNAL
    for stage, expected in errors.RESOLVER_STAGE_CODES.items():
        exc = resolver.ResolverBuildError(stage, "boom")
        assert exc.code == expected
        assert exc.as_dict()["code"] == expected


def test_document_view_budget_carries_the_pattern_volume_keys(store) -> None:
    """A document view keeps the gathered pattern -> volume-key mapping in its budget."""
    from strength_coach.prescribe.store_view import DocumentView

    source = _gathered_document(store)
    view = DocumentView.from_inputs(source)
    assert view.budget.pattern_volume_keys.get("squat_unilateral") == "squat"

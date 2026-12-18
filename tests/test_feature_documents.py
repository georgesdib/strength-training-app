"""WP3: the feature layer resolves from documents, not from files or a connection.

`settings_profile.feature_settings` used to read eleven YAML documents and the volume budget
per call. The core-boundary path needs the same resolution from an injected document, so the
two halves are separated: `features_from_documents` is pure, `feature_settings` gathers and
delegates.

Two properties matter:

1. **Parity.** For the shipped configuration, resolution from documents is field-identical to
   resolution from files. A difference here would silently change every prescription.
2. **Immutability.** The documents are frozen, and the pure path must not mutate or require
   mutable input; the budget merges a profile overlay into a copy.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from strength_coach import settings_profile
from strength_coach.features import (
    continuity_calibration,
    deload,
    demands,
    e1rm_calibration,
    e1rm_decay,
    exposure,
    fatigue_fitness,
    high_intensity_exposure,
    recent_stress,
    test_cadence,
    volume,
)
from strength_coach.prescribe import schemes, selection, volume_budget
from strength_coach.prescribe.gather import load_config_bundle
from strength_coach.store import db
from strength_coach.utils import exercises as exercises_mod
from strength_coach.utils import paths, yaml_files

DOCUMENT_LOADS = [
    pytest.param(
        deload.DeloadConfig, paths.config_dir("deload.v1.yaml"), id="deload",
    ),
    pytest.param(
        e1rm_calibration.E1RMCalibrationConfig,
        paths.e1rm_calibration_yaml(),
        id="e1rm-calibration",
    ),
    pytest.param(
        e1rm_decay.DecayConfig, paths.e1rm_decay_yaml(), id="e1rm-decay",
    ),
    pytest.param(
        continuity_calibration.CalibrationConfig,
        paths.continuity_calibration_yaml(),
        id="continuity",
    ),
    pytest.param(
        fatigue_fitness.ModelConfig, paths.fatigue_fitness_yaml(), id="fatigue",
    ),
    pytest.param(
        recent_stress.StressConfig, paths.stress_yaml(), id="stress",
    ),
    pytest.param(
        test_cadence.CadenceConfig, paths.config_dir("test-cadence.v1.yaml"),
        id="test-cadence",
    ),
    pytest.param(
        high_intensity_exposure.ExposureConfig,
        paths.config_dir("high-intensity-exposure.v1.yaml"),
        id="exposure",
    ),
]


def test_schemes_and_exposure_ratio_from_document_match_load() -> None:
    """The two remaining single-document configs build identically from files or documents."""
    assert schemes.Schemes.from_document(
        yaml_files.load_yaml_file(paths.schemes_yaml())
    ) == schemes.Schemes.load()
    assert exposure.ExposureConfig.from_document(
        yaml_files.load_yaml_file(paths.exposure_yaml())
    ) == replace(exposure.ExposureConfig.load(), source_path=Path())


@pytest.mark.parametrize(("config_type", "source"), DOCUMENT_LOADS)
def test_from_document_matches_load(config_type, source) -> None:
    """The document path and the file path build the same object from the shipped file."""
    document = config_type.from_document(yaml_files.load_yaml_file(source), source=source)
    assert document == config_type.load()


def test_the_demand_catalogue_from_document_matches_load() -> None:
    """WP1b: the merged catalogue and its provenance digest agree with the file path.

    `read_document` is the adapter half of `load`; it returns exactly the arguments the document
    entry point takes, so this compares the two parsers rather than two copies of the merger.
    """
    raw, digest, source, overlay_path = demands.read_document()
    document = demands.DemandCatalogue.from_document(
        raw, digest=digest, source=source, overlay_path=overlay_path,
    )
    assert document == demands.load()
    assert document.claims and document.digest


def test_the_selection_document_from_document_matches_load() -> None:
    """WP1b: the legacy selection document is gathered and parses the same either way."""
    bundle = load_config_bundle()
    assert bundle.selection
    assert selection.SelectionConfig.from_document(
        bundle.selection, source=paths.selection_yaml(),
    ) == selection.SelectionConfig.load()


def test_the_document_taxonomy_matches_the_singleton() -> None:
    """The taxonomy rebuilt from the document is the one the file path builds.

    The dataclass holds compiled regular expressions, which do not compare by value, so the
    structural comparison is explicit: entities, aliases and pattern sources.
    """
    from strength_coach.prescribe import gather

    catalogue = gather.catalogue_inputs()
    rebuilt = exercises_mod.Taxonomy.from_document(
        catalogue.taxonomy, catalogue.overrides.get("taxonomy") or {}
    )
    shipped = exercises_mod.taxonomy()
    assert rebuilt.version == shipped.version
    # The document freezes every sequence to a tuple; the file-loaded singleton keeps lists.
    # Compare the values, not the container kind.
    assert _plain(rebuilt.entities) == _plain(shipped.entities)
    assert _plain(rebuilt.aliases) == _plain(shipped.aliases)
    assert [(pattern.pattern, _plain(meta)) for pattern, meta in rebuilt.patterns] == [
        (pattern.pattern, _plain(meta)) for pattern, meta in shipped.patterns
    ]


def _plain(value):
    """Normalise tuple/list containers so the two taxonomy paths compare by value."""
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def test_volume_from_document_matches_load() -> None:
    """Volume reads two documents, so its parity check passes both."""
    config = volume.VolumeConfig.from_document(
        yaml_files.load_yaml_file(paths.config_dir("volume.v1.yaml")),
        yaml_files.load_yaml_file(paths.config_dir("volume-indirect.v1.yaml")),
        source=paths.config_dir("volume.v1.yaml"),
    )
    assert config == volume.VolumeConfig.load()
    assert config.indirect_by_group


def test_budget_from_document_matches_load_without_profile() -> None:
    """An injected budget document equals the file-loaded budget when no profile exists."""
    bundle = load_config_bundle()
    assert volume_budget.BudgetConfig.from_document(
        bundle.volume, bundle.volume_indirect,
    ) == replace(volume_budget.BudgetConfig.load(), source_path=Path())


def test_budget_from_document_merges_profile_without_mutating_it() -> None:
    """The profile overlay is input; merging it must not write through to the document."""
    bundle = load_config_bundle()
    overlay = {"main_lift_floor": 3}
    config = volume_budget.BudgetConfig.from_document(
        bundle.volume, bundle.volume_indirect, profile_budget=overlay,
    )
    assert config.main_lift_floor == 3
    assert overlay == {"main_lift_floor": 3}
    assert (bundle.volume.get("budget") or {}).get("main_lift_floor") != 3


def test_config_bundle_is_frozen() -> None:
    """A gathered bundle cannot be mutated, so two builds from it cannot disagree."""
    bundle = load_config_bundle()
    with pytest.raises(TypeError):
        bundle.volume["injected"] = True
    with pytest.raises(TypeError):
        bundle.warmup["enabled"] = False


def _store():
    return db.Store(":memory:")


def test_gathered_history_matches_the_engine_reader() -> None:
    """The document's frames are the frames `History.load` reads today."""
    from strength_coach.prescribe.gather import history_inputs
    from strength_coach.rules.context import History

    store = _store()
    try:
        gathered = history_inputs(store.connection)
        direct = History.load(store.connection)
    finally:
        store.close()
    assert gathered.sets.equals(direct.sets)
    assert gathered.sessions.equals(direct.sessions)


def test_gathered_dated_state_matches_the_rule_context() -> None:
    """The document's dated fields are the ones the rule context derives today."""
    from strength_coach.prescribe.gather import dated_state_inputs
    from strength_coach.rules.context import dated_state

    store = _store()
    try:
        gathered = dated_state_inputs(store.connection, "2026-01-05")
        direct = dated_state(store.connection, "2026-01-05")
    finally:
        store.close()
    assert (
        gathered.symptom_flare,
        gathered.symptom_level,
        gathered.symptom_on,
        gathered.block_week_index,
        gathered.gap_days,
    ) == (
        direct.symptom_flare,
        direct.symptom_level,
        direct.symptom_on,
        direct.block_week_index,
        direct.gap_days,
    )


def test_gathered_profile_matches_the_profile_row_and_registry() -> None:
    """The document's profile half is the row and registry the build reads today."""
    from strength_coach.prescribe.gather import profile_inputs
    from strength_coach.store import queries

    store = _store()
    try:
        conn = store.connection
        settings_profile.save(
            conn,
            set_values={"undulation.cycle_weeks": 3, "budget": {"tolerance": 0.15}},
            effective_from="2026-01-01",
        )
        gathered = profile_inputs(conn, "2026-01-05")
        row = queries.athlete_profile(conn, as_of="2026-01-05") or {}
        version = settings_profile.latest(conn, "2026-01-05")
        values = settings_profile.resolved_registry(version["overrides"])
    finally:
        store.close()
    assert gathered.profile_id == version["profile_id"]
    assert gathered.max_session_minutes == row.get("max_session_minutes")
    assert gathered.overrides == version["overrides"]
    assert gathered.values["undulation.cycle_weeks"] == values["undulation.cycle_weeks"] == 3
    # Freezing turns the registry's lists into tuples; the content is unchanged.
    assert list(gathered.values["warmup.percents"]) == values["warmup.percents"]
    assert set(gathered.values) == set(values)


def test_features_from_documents_matches_feature_settings() -> None:
    """Pure resolution with no stored profile equals the conn adapter's resolution."""
    bundle = load_config_bundle()
    store = _store()
    try:
        resolved = settings_profile.feature_settings(store.connection, "2026-01-05")
    finally:
        store.close()
    pure = settings_profile.features_from_documents(
        settings_profile.resolved_registry({}), {}, bundle,
    )
    assert _without_sources(pure) == _without_sources(resolved)


def test_features_from_documents_applies_stored_overrides() -> None:
    """Every override family resolves identically on both paths."""
    bundle = load_config_bundle()
    store = _store()
    try:
        conn = store.connection
        settings_profile.save(
            conn,
            set_values={
                "undulation.enabled": False,
                "undulation.cycle_weeks": 3,
                "deload.scheduled.every_weeks": 5,
                "deload.prescription.load_multiplier": 0.85,
                "volume.ledger.set_accounting": "effective",
                "volume.landmarks.squat.mev": 8,
                "e1rm.window_days": 70,
                "e1rm.decay.weekly_decay": 0.02,
                "e1rm.calibration.min_tests": 4,
                "continuity.factor_floor": 0.8,
                "fatigue.pooling_k": 12,
                "test_cadence.every_weeks": 8,
                "warmup.percents": [0.5, 0.75, 0.9],
                "high_intensity.override": {"lookback_days": 10},
                "budget": {"tolerance": 0.15},
            },
            effective_from="2026-01-01",
            guard_confirmed=True,
            reason="test override family parity",
        )
        resolved = settings_profile.feature_settings(conn, "2026-01-05", config=bundle)
        row = settings_profile.latest(conn, "2026-01-05")
        budget = volume_budget.BudgetConfig.from_document(
            bundle.volume,
            bundle.volume_indirect,
            profile_budget=settings_profile.budget_overrides(conn, "2026-01-05"),
        )
    finally:
        store.close()

    overrides = row["overrides"]
    pure = settings_profile.features_from_documents(
        settings_profile.resolved_registry(overrides),
        overrides,
        bundle,
        profile_id=row["profile_id"],
        budget=budget,
    )
    assert _without_sources(pure) == _without_sources(resolved)
    assert resolved.deload.every_weeks == 5
    assert resolved.warmup.percents == (0.5, 0.75, 0.9)
    assert resolved.budget.tolerance == 0.15


def _without_sources(settings) -> dict:
    """Drop `source_path` so a file-built and document-built value compare on content."""
    fields = (
        "undulation", "deload", "volume", "thresholds", "decay", "calibration",
        "continuity", "fatigue", "test_cadence", "warmup", "exposure", "budget",
    )
    out = {name: getattr(settings, name) for name in fields}
    return {
        name: replace(value, source_path=Path()) if hasattr(value, "source_path") else value
        for name, value in out.items()
    } | {
        "maximal_hinge_allowed": settings.maximal_hinge_allowed,
        "spinal_cap": settings.spinal_cap,
        "spinal_costs": settings.spinal_costs,
        "profile_id": settings.profile_id,
    }


def test_taxonomy_from_document_matches_load() -> None:
    """The taxonomy builds identically from its two documents or from the files."""
    from strength_coach.utils import exercises as exercises_mod

    overrides_source = paths.exercise_overrides_yaml()
    document = exercises_mod.Taxonomy.from_document(
        yaml_files.load_yaml_file(paths.taxonomy_yaml()),
        yaml_files.load_yaml_file(overrides_source) if overrides_source.exists() else None,
    )
    loaded = exercises_mod.Taxonomy.load()
    assert document.entities == loaded.entities
    assert document.aliases == loaded.aliases
    assert document.version == loaded.version


def test_gathered_catalogue_carries_the_taxonomy_and_demands() -> None:
    """The catalogue half of the document is the shipped taxonomy and its overrides."""
    from strength_coach.prescribe.gather import catalogue_inputs

    catalogue = catalogue_inputs()
    assert catalogue.taxonomy["entities"]
    assert catalogue.demands
    assert "taxonomy" in catalogue.overrides
    assert "exceptions" in catalogue.overrides
    assert len(catalogue.taxonomy["entities"]) > 100

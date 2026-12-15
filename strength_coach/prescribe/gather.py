"""Adapters that gather the input document from the machine.

`inputs.py` defines what the core is allowed to read. This module is the other half: it reads
the database and the `config/` directory and turns them into that document. Nothing here is
imported by the core, so the core never gains a database, a file or a clock dependency by
accident.

The configuration, profile, history and dated halves are here today. The catalogue joins them
as the engine is threaded through in WP3.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from strength_coach.prescribe.inputs import (
    CatalogueInputs,
    ConfigBundle,
    DatedStateInputs,
    DerivedInputs,
    HistoryInputs,
    ProfileInputs,
)
from strength_coach.store import queries
from strength_coach.utils import paths, yaml_files


def _read(source: Path) -> dict[str, Any]:
    """Read one document, treating an empty file as an empty document.

    A missing file still raises, exactly as every `load()` it stands in for does; callers that
    tolerate absence check `is_file()` first.
    """
    return yaml_files.load_yaml_file(source) or {}


def _deep_merge(base: dict, extra: dict) -> None:
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value


def _volume_document() -> dict[str, Any]:
    """The volume document with the local overlay already merged.

    The overlay is part of the input, not state the core may re-read, so it is folded in here
    and never mentioned again downstream.
    """
    source = paths.config_dir("volume.v1.yaml")
    raw = _read(source)
    overlay = source.with_name("volume.local.yaml")
    if overlay.is_file():
        _deep_merge(raw, _read(overlay))
    return raw


def _optional(source: Path) -> Mapping[str, Any]:
    return _read(source) if source.is_file() else {}


def _read_text(source: Path) -> str:
    """Read a document as its exact text; provenance digests are computed over these bytes."""
    return source.read_text(encoding="utf-8")


def load_config_bundle() -> ConfigBundle:
    """Read every configuration document the engine needs into one bundle.

    Parsing is memoised by `yaml_files` on each file's stamp, so repeated calls in one process
    re-parse only what changed. The returned bundle is frozen.
    """
    return ConfigBundle(
        thresholds=_read(paths.thresholds_yaml()),
        volume=_volume_document(),
        volume_indirect=_optional(paths.config_dir("volume-indirect.v1.yaml")),
        warmup=_read(paths.config_dir("warmup.v1.yaml")),
        minimum_session=_read(paths.config_dir("minimum-session.v1.yaml")),
        role_quality=_read(paths.config_dir("resolver-role-quality.v1.yaml")),
        selection_comparability=_read(paths.config_dir("selection-comparability.v1.yaml")),
        selection_tax=_read(paths.config_dir("selection-tax.v1.yaml")),
        technique_throttle=_read(paths.config_dir("technique-throttle.v1.yaml")),
        undulation=_read(paths.undulation_yaml()),
        variants=_read(paths.config_dir("variants.v1.yaml")),
        programme_rules=_read(paths.programme_rules_yaml()),
        deload=_read(paths.config_dir("deload.v1.yaml")),
        decay=_read(paths.e1rm_decay_yaml()),
        calibration=_read(paths.e1rm_calibration_yaml()),
        continuity=_read(paths.continuity_calibration_yaml()),
        fatigue=_read(paths.fatigue_fitness_yaml()),
        test_cadence=_read(paths.config_dir("test-cadence.v1.yaml")),
        exposure=_read(paths.config_dir("high-intensity-exposure.v1.yaml")),
        stress=_read(paths.stress_yaml()),
        injuries=_read(paths.injuries_yaml()),
        injury_preference=_read(paths.injury_preference_yaml()),
        schemes=_read(paths.schemes_yaml()),
        exposure_ratio=_optional(paths.exposure_yaml()),
        session_types=_read_text(paths.session_types_yaml()),
        resolver_policy=_read_text(paths.template_resolver_yaml()),
        rule_document=_read_text(paths.programme_rules_yaml()),
    )


def history_inputs(conn, *, start: str | None = None, end: str | None = None) -> HistoryInputs:
    """The enriched frames the engine reads, loaded once for the whole build.

    `History.load` is what every caller uses today, so the document carries exactly its
    frames — including the ISO-week column and the derived e1RM fields. The engine slices
    them with `History.until`, so one document serves the twelve-session forecast.
    """
    from strength_coach.rules.context import History

    history = History.load(conn, start=start, end=end)
    return HistoryInputs(sets=history.sets, sessions=history.sessions)


def dated_state_inputs(conn, as_of: str) -> DatedStateInputs:
    """The point-in-time context fields for one date, as `rules.context.dated_state` derives them."""
    from strength_coach.rules.context import dated_state

    state = dated_state(conn, as_of)
    return DatedStateInputs(
        symptom_flare=state.symptom_flare,
        symptom_level=state.symptom_level,
        symptom_on=state.symptom_on,
        block_week_index=state.block_week_index,
        gap_days=state.gap_days,
    )


def profile_inputs(conn, as_of: str) -> ProfileInputs:
    """The athlete profile row plus the settings registry resolved for one date."""
    from strength_coach import settings_profile
    from strength_coach.store import queries

    row = queries.athlete_profile(conn, as_of=as_of) or {}
    version = settings_profile.latest(conn, as_of)
    overrides = dict(version["overrides"]) if version else {}
    return ProfileInputs(
        profile_id=version["profile_id"] if version else None,
        max_session_minutes=row.get("max_session_minutes"),
        values=settings_profile.resolved_registry(overrides),
        overrides=overrides,
    )


def catalogue_inputs() -> CatalogueInputs:
    """The exercise taxonomy, its UI overrides and the demand catalogue, pre-parsed.

    The taxonomy keeps two documents because they have different owners: the reviewed base
    (`catalogue.v1.yaml`) and the athlete's field-wise overrides. `overrides` is the catalogue
    exception list; the demand overlay is folded into `demands` by the caller that needs it.
    """
    overrides_source = paths.exercise_overrides_yaml()
    return CatalogueInputs(
        taxonomy=_read(paths.taxonomy_yaml()),
        demands=_optional(paths.exercise_demands_yaml()),
        overrides={
            "taxonomy": _read(overrides_source) if overrides_source.exists() else {},
            "exceptions": _optional(paths.config_dir("catalogue-exceptions.yaml")),
        },
    )


def derived_inputs(store, *, window_days: int) -> DerivedInputs:
    """The dated decisions and reads a build consumes, resolved once through the view.

    `window_days` is the e1RM window the build will use, so the calibration factors gathered
    here are the ones it would have computed itself.
    """
    return DerivedInputs(
        required_minutes=store.required_target(),
        exposure_status=store.exposure_status(),
        test_cadence=store.test_cadence_status(),
        e1rm_factors=store.e1rm_factors(window_days=window_days),
        same_date_sessions=store.sessions(start=store.for_date, end=store.for_date),
        profile=store.athlete_profile(as_of=store.for_date),
        injury_signal=store.injury_signal(),
        constraints=store.athlete_constraints(as_of=store.for_date),
        constraints_ratings=store.exercise_suitability(as_of=store.for_date),
        e1rm_overrides=store.e1rm_overrides(),
        e1rm_withdrawals=queries.e1rm_override_withdrawals(store.conn),
        declared_breaks=store.declared_breaks(),
        exposure_report=store.exposure_report(),
        suitability=store.exercise_suitability(as_of=store.for_date),
        dwell_counts=store.dwell_counts(),
        last_used=store.last_used(before_date=store.for_date),
        choice_history=(),
        settings_state=store.settings_state(),
        sessions=store.sessions(end=store.for_date),
        clean_sets=store.clean_sets(end=store.for_date),
        volume_exemptions=queries.volume_exemptions(
            store.conn, start="0000-01-01", end="9999-12-31",
        ),
        training_days=store.training_days(end=store.for_date, with_exercises=False),
        high_intensity_exposures=store.high_intensity_exposures(end=store.for_date),
        last_session_before=store.last_session_before(before=store.for_date),
        session_dates=store.session_dates(start="0000-01-01", end=store.for_date),
        dated=dated_state_inputs(store.conn, store.for_date),
    )

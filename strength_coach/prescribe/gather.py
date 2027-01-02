"""Adapters that gather the input document from the machine.

`inputs.py` defines what the core is allowed to read. This module is the other half: it reads
the database and the `config/` directory and turns them into that document. Nothing here is
imported by the core, so the core never gains a database, a file or a clock dependency by
accident.

The configuration, profile, history and dated halves are here today. The catalogue joins them
as the engine is threaded through in WP3.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

from strength_coach.features import demands as demands_feature
from strength_coach.prescribe.inputs import (
    CatalogueInputs,
    ConfigBundle,
    DatedStateInputs,
    DerivedInputs,
    HistoryInputs,
    ProfileInputs,
)
from strength_coach.store import queries
from strength_coach.utils import config_io


def _read(key: str) -> dict[str, Any]:
    """Read one registered document, treating an empty file as an empty document.

    A missing file still raises, exactly as every `load()` it stands in for does; callers that
    tolerate absence use `_optional`.
    """
    return config_io.load_yaml(key)[0] or {}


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
    raw = _read("volume")
    overlay = config_io.document_path("volume_local")
    if overlay.is_file():
        # Copied: the parsed file is shared, and the core must read it without the overlay.
        raw = copy.deepcopy(raw)
        _deep_merge(raw, config_io.load_yaml("volume_local", overlay)[0] or {})
    return raw


def _optional(key: str) -> Mapping[str, Any]:
    """Read a document a bare checkout may not ship, treating absence as empty."""
    return config_io.load_optional_yaml(key)[0] or {}


def _read_text(key: str) -> str:
    """Read a document as its exact text; provenance digests are computed over these bytes."""
    return config_io.read_text(key)[0]


def load_config_bundle() -> ConfigBundle:
    """Read every configuration document the engine needs into one bundle.

    Parsing is memoised by `yaml_files` on each file's stamp, so repeated calls in one process
    re-parse only what changed. The returned bundle is frozen.
    """
    return ConfigBundle(
        thresholds=_read("thresholds"),
        volume=_volume_document(),
        volume_indirect=_optional("volume_indirect"),
        warmup=_read("warmup"),
        minimum_session=_read("minimum_session"),
        role_quality=_read("role_quality"),
        selection_comparability=_read("selection_comparability"),
        selection_tax=_read("selection_tax"),
        technique_throttle=_read("technique_throttle"),
        undulation=_read("undulation"),
        collections=_read("catalogue"),
        programme_rules=_read("programme_rules"),
        deload=_read("deload"),
        decay=_read("e1rm_decay"),
        continuity=_read("continuity_calibration"),
        fatigue=_read("fatigue_fitness"),
        guard=_read("recovery_guard"),
        stress=_read("stress"),
        injuries=_read("injuries"),
        injury_preference=_read("injury_preference"),
        selection=_read("selection"),
        patterns=_read("patterns"),
        settings_defaults=_read("settings_defaults"),
        schemes=_read("schemes"),
        exposure_ratio=_optional("exposure"),
        session_types=_read_text("session_types"),
        resolver_policy=_read_text("template_resolver"),
        rule_document=_read_text("programme_rules"),
    )


def history_inputs(conn, *, start: str | None = None, end: str | None = None,
                   e1rm_rep_caps: tuple[int, int] | None = None) -> HistoryInputs:
    """The enriched frames the engine reads, loaded once for the whole build.

    `History.load` is what every caller uses today, so the document carries exactly its
    frames — including the ISO-week column and the derived e1RM fields. The engine slices
    them with `History.until`, so one document serves the twelve-session forecast.
    `e1rm_rep_caps` is the profile-resolved (reliable, usable) pair; absent, the
    thresholds-YAML caps apply.
    """
    from strength_coach.rules.context import History

    history = History.load(
        conn, start=start, end=end, e1rm_rep_caps=e1rm_rep_caps
    )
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
    """The athlete profile row plus the configuration the core resolved for one date."""
    from strength_coach import core_config

    row = queries.athlete_profile(conn, as_of=as_of) or {}
    config = core_config.for_connection(conn, as_of)
    return ProfileInputs(
        profile_id=config.profile_id,
        max_session_minutes=row.get("max_session_minutes"),
        values=config.values,
        overrides=config.overrides,
        policies=config.policies,
    )


def catalogue_inputs() -> CatalogueInputs:
    """The exercise taxonomy, catalogue exceptions and the demand catalogue, pre-parsed.

    `overrides` is the catalogue exception list; an older saved document may still carry a
    taxonomy override map, which the document path keeps merging for replay compatibility.
    The demand document is already merged with its local overlay here, so a document build
    carries the same levels the adapter would read.
    """
    return CatalogueInputs(
        taxonomy=_read("taxonomy"),
        demands=demands_feature.effective_document(),
        overrides={
            "exceptions": _optional("catalogue_exceptions"),
        },
    )


def derived_inputs(
    store,
    *,
    window_days: int,
    session_type: str | None = None,
    template: Any | None = None,
) -> DerivedInputs:
    """The dated decisions and reads a build consumes, resolved once through the view.

    `window_days` is the e1RM window the build will use, so the calibration factors gathered
    here are the ones it would have computed itself.

    `session_type` opts the document into the resolver's history inputs. The live adapter does
    not need them: its generator and role-quality read still go through the store's connection.
    A document build has no connection, so a caller that wants a replayable request must name
    the session type; the choice history and the performed-slot map are then resolved here and
    carried in the document. `template` is optional and exists so a caller that already parsed
    the session template can supply the same slot ids the build will use; otherwise it is
    rebuilt from the document's own session-template text, never from `config/`.

    The configured template's slot ids travel beside the performed-slot map. The map is keyed
    by configured position, while the evaluator ranks the resolver's *shaped* template, and
    shaping can prune optional slots; carrying the ids lets the reader remap by identity
    instead of silently reading the wrong slot.
    """
    choice_history: Any = ()
    previous_choices: Mapping[int, str] = {}
    template_slot_ids: tuple[str, ...] = ()
    if session_type is not None:
        from strength_coach.prescribe import role_quality, templates

        choice_history = store.choice_history(session_type, store.for_date)
        base = template or templates.SessionTemplate.from_document(
            session_type, store.config.session_types,
            collections_document=store.config.collections,
            entities=(store.taxonomy.entities if store.taxonomy is not None else None),
            patterns_document=store.config.patterns,
        )
        template_slot_ids = tuple(slot.id for slot in base.slots)
        previous_choices = role_quality.previous_choices(
            store.conn,
            session_type=session_type,
            before_date=store.for_date,
            slot_ids=template_slot_ids,
        )
    return DerivedInputs(
        required_minutes=store.required_target(),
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
        choice_history=choice_history,
        previous_choices=previous_choices,
        template_slot_ids=template_slot_ids,
        settings_state=store.settings_state(),
        sessions=store.sessions(end=store.for_date),
        clean_sets=store.clean_sets(end=store.for_date),
        volume_exemptions=queries.volume_exemptions(
            store.conn, start="0000-01-01", end="9999-12-31",
        ),
        training_days=store.training_days(end=store.for_date, with_exercises=False),
        last_session_before=store.last_session_before(before=store.for_date),
        session_dates=store.session_dates(start="0000-01-01", end=store.for_date),
        dated=dated_state_inputs(store.conn, store.for_date),
    )

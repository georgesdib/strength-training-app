"""WP4 programme header: trained week, DUP, deload and competition context."""

from __future__ import annotations

import datetime as dt
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import make_training
from intelligence_support import FixedClock, enabled_config, service

from strength_coach import settings_profile
from strength_coach.features import deload, programme
from strength_coach.intelligence import INTERNAL_PRINCIPAL, methods, resources
from strength_coach.intelligence.reports import weekly_review
from strength_coach.rules import RuleDocumentError
from strength_coach.store import db, importer, repositories

ROWS = [
    {"Date": "2024-01-01", "Exercise": "Trap Bar Deadlift", "Weight_Used": "180",
     "RIR": "2", "Reps_Done": "3"},
    {"Date": "2024-01-08", "Exercise": "Trap Bar Deadlift", "Weight_Used": "180",
     "RIR": "2", "Reps_Done": "3"},
    {"Date": "2024-01-15", "Exercise": "Trap Bar Deadlift", "Weight_Used": "180",
     "RIR": "2", "Reps_Done": "3"},
]


@contextmanager
def store_with(*, anchor="2024-01-01", competition_date=None):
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
            block_start_date=anchor,
            competition_date=competition_date,
        )
        yield store
    finally:
        store.close()


def test_header_without_an_anchor_has_no_trained_week() -> None:
    with store_with(anchor=None) as store:
        header = programme.header(store.connection, "2024-01-15")
    assert header["trained_week"] is None
    assert "dup" not in header
    assert header["deload"]["calendar_week"] is None
    assert header["deload"]["status"] == "none"
    assert "competition" not in header


def test_header_reports_trained_week_dup_and_calendar_week() -> None:
    with store_with() as store:
        header = programme.header(store.connection, "2024-01-15")
    assert header["trained_week"] == 3
    assert header["dup"] == {
        "enabled": True,
        "cycle_weeks": 4,
        "cycle_week": 3,
        "main_scheme": "maximal",
        "accessory_scheme": "accessory",
    }
    assert header["deload"]["calendar_week"] == 3
    assert header["deload"]["status"] == "none"
    # "none" is a clean evaluation, not a silent failure: the status is carried separately.
    assert header["deload"]["evaluation"]["status"] in {"not_activated", "disabled"}
    assert header["deload"]["evaluation"]["failures"] == []


@pytest.mark.python_paths
def test_header_reports_a_failed_reactive_evaluation(monkeypatch) -> None:
    def broken(*args, **kwargs):
        raise RuleDocumentError("missing rule document")

    monkeypatch.setattr(deload, "evaluate", broken)
    with store_with() as store:
        header = programme.header(store.connection, "2024-01-15")
    assert header["deload"]["status"] == "none"
    assert header["deload"]["evaluation"]["status"] == "failed"
    assert header["deload"]["evaluation"]["failures"] == [{
        "trigger": "spinal_overload",
        "error": "RuleDocumentError: missing rule document",
    }]


@pytest.mark.python_paths
def test_header_passes_resolved_injury_policy_to_reactive_deload(monkeypatch) -> None:
    seen: dict[str, Any] = {}

    def capture(*_args, **kwargs):
        seen.update(kwargs)
        return None

    with store_with() as store:
        settings_profile.save(
            store.connection,
            set_values={"injuries.regions.low_back.attribution_scope": True},
            effective_from="2000-01-01",
        )
        monkeypatch.setattr(deload, "reactive_decision", capture)
        programme.header(store.connection, "2024-01-15")

    injury = seen["injury_config"]
    assert injury.regions["low_back"].attribution_scope_enabled is True


def test_header_marks_a_live_plan_deload_active() -> None:
    with store_with() as store:
        header = programme.header(
            store.connection,
            "2024-01-15",
            live_plan={"notes": {"deload": {
                "trigger": "reactive",
                "reason": "two consecutive flaring sessions",
            }}},
        )
    assert header["deload"]["status"] == "active"
    assert header["deload"]["trigger"] == "reactive"
    assert "flaring" in header["deload"]["reason"]


def test_header_reports_a_scheduled_deload_as_suggested() -> None:
    with store_with() as store:
        settings_profile.save(
            store.connection,
            set_values={"deload.scheduled.every_weeks": 2},
            effective_from="2024-01-01",
        )
        header = programme.header(store.connection, "2024-01-08")
    assert header["deload"]["status"] == "suggested"
    assert "scheduled deload" in header["deload"]["reason"]


def test_header_reports_competition_days_and_window() -> None:
    with store_with(competition_date="2024-02-01") as store:
        header = programme.header(store.connection, "2024-01-15")
        past = programme.header(store.connection, "2024-02-15")
    assert header["competition"] == {
        "date": "2024-02-01",
        "days_until": 17,
        "window": "peak",
    }
    assert past["competition"]["days_until"] is None
    assert past["competition"]["window"] == "none"


def test_programme_resource_exposes_the_header_facts(monkeypatch) -> None:
    monkeypatch.setattr(
        deload,
        "decision",
        lambda *args, **kwargs: pytest.fail(
            "programme resource must consume the header, not call deload.decision"
        ),
    )
    with store_with(competition_date="2024-02-01") as store:
        envelope = resources.programme_current(
            store.connection,
            config=enabled_config(),
            clock=FixedClock(day=dt.date(2024, 1, 15)),
        )
    assert envelope.facts["trained_week"].value == 3
    assert envelope.facts["dup"].value["cycle_week"] == 3
    assert envelope.facts["competition"].value["days_until"] == 17
    assert envelope.facts["deload"].value["calendar_week"] == 3
    assert envelope.facts["trained_week"].method in methods.METHODS


def test_weekly_review_programme_section_carries_the_header(monkeypatch) -> None:
    monkeypatch.setattr(
        deload,
        "decision",
        lambda *args, **kwargs: pytest.fail(
            "weekly review must consume the header, not call deload.decision"
        ),
    )
    with store_with() as store:
        section, _coverage = weekly_review._programme_section(store.connection, "2024-01-15")
    assert section.value["trained_week"] == 3
    assert section.value["dup"]["cycle_week"] == 3
    assert section.value["deload_calendar_week"] == 3
    assert section.method == "strength_coach.features.programme.header"


def test_overview_and_weekly_review_report_a_suggested_deload_as_present() -> None:
    with store_with() as store:
        settings_profile.save(
            store.connection,
            set_values={"deload.scheduled.every_weeks": 2},
            effective_from="2024-01-01",
        )
        result = service(store.connection).execute(
            INTERNAL_PRINCIPAL,
            "get_training_overview",
            {"as_of": "2024-01-08", "window_weeks": 4},
        )
        section, _coverage = weekly_review._programme_section(
            store.connection, "2024-01-08"
        )
    assert result.ok, result.error
    deload_value = result.envelope.facts["deload"].value
    assert deload_value["active"] is True
    assert deload_value["trigger"] == "scheduled"
    assert deload_value["block_week"] == 2
    assert section.value["deload_status"] == "suggested"
    assert section.value["deload"] == "active"


def test_programme_resource_keeps_a_suggested_deload_inactive() -> None:
    with store_with() as store:
        settings_profile.save(
            store.connection,
            set_values={"deload.scheduled.every_weeks": 2},
            effective_from="2024-01-01",
        )
        envelope = resources.programme_current(
            store.connection,
            config=enabled_config(),
            clock=FixedClock(day=dt.date(2024, 1, 8)),
        )
    assert envelope.facts["deload"].value["status"] == "suggested"
    assert envelope.facts["deload"].value["active"] is False


def _scheduled(owner_decision: str | None = None, owner_decision_id: int | None = None):
    """A due scheduled event with a persisted owner decision, for header precedence."""
    return deload.DeloadDecision(
        reason="scheduled deload (block week 3; every 2 weeks)",
        trigger="scheduled",
        block_week=3,
        event_id="scheduled:2024-01-01:2024-01-15",
        schedule_anchor="2024-01-01",
        window_starts_on="2024-01-15",
        window_ends_on="2024-01-21",
        owner_decision=owner_decision,
        owner_decision_id=owner_decision_id,
    )


def _reactive_local():
    """A local reactive deload covering one attributed lift."""
    return deload.DeloadDecision(
        reason="local reactive deload -- Core (2024-01-10 level 1)",
        trigger="reactive_local",
        block_week=3,
        scope="local",
        regions=("core",),
        exercise_ids=("ab_wheel",),
        attribution=(
            {
                "region": "core",
                "exercise_id": "ab_wheel",
                "label": "Ab Wheel",
                "confidence": "strong",
            },
        ),
    )


@pytest.mark.python_paths
def test_header_prefers_an_accepted_scheduled_decision_over_a_local_reactive_one(
    monkeypatch,
) -> None:
    with store_with() as store:
        monkeypatch.setattr(
            deload, "scheduled_decision", lambda *args, **kwargs: _scheduled("accepted", 7)
        )
        monkeypatch.setattr(
            deload, "reactive_decision", lambda *args, **kwargs: _reactive_local()
        )
        header = programme.header(store.connection, "2024-01-15")
    assert header["deload"]["status"] == "active"
    assert header["deload"]["trigger"] == "scheduled"
    assert header["deload"]["decision"] == "accepted"
    assert header["deload"]["event_id"] == "scheduled:2024-01-01:2024-01-15"


@pytest.mark.python_paths
def test_header_reports_a_deferral_alongside_the_active_local_deload(monkeypatch) -> None:
    with store_with() as store:
        monkeypatch.setattr(
            deload, "scheduled_decision", lambda *args, **kwargs: _scheduled("deferred", 9)
        )
        monkeypatch.setattr(
            deload, "reactive_decision", lambda *args, **kwargs: _reactive_local()
        )
        header = programme.header(store.connection, "2024-01-15")
    # The local deload is genuinely active, so "none" would be wrong even though the
    # scheduled event is deferred and no longer actionable.
    assert header["deload"]["status"] == "active"
    assert header["deload"]["trigger"] == "reactive_local"
    assert header["deload"]["decision"] == "deferred"


def test_suggestion_copy_names_the_local_deload_already_in_force() -> None:
    text = deload.suggestion_copy(_scheduled(), _reactive_local())
    assert "already reducing Ab Wheel" in text
    assert "accepting applies the full deload" in text
    assert "load x0.90" in text


def test_suggestion_copy_without_a_local_deload_has_no_overlap_sentence() -> None:
    text = deload.suggestion_copy(_scheduled())
    assert "already reducing" not in text
    assert "Accepting applies" in text


def test_forecast_annotates_the_event_while_a_local_deload_is_active(monkeypatch) -> None:
    with store_with() as store:
        monkeypatch.setattr(
            deload, "scheduled_decision", lambda *args, **kwargs: _scheduled()
        )
        monkeypatch.setattr(
            deload, "reactive_decision", lambda *args, **kwargs: _reactive_local()
        )
        entries = programme.build_programme(
            store.connection, start="2024-01-15", weeks=1, per_week=1
        )
    assert entries[0].deload_applied is True
    assert entries[0].deload_suggestion is not None
    assert "already reducing" in entries[0].deload_suggestion


@pytest.mark.python_paths
def test_header_surfaces_a_due_event_while_a_local_deload_is_active(monkeypatch) -> None:
    with store_with() as store:
        monkeypatch.setattr(
            deload, "scheduled_decision", lambda *args, **kwargs: _scheduled()
        )
        monkeypatch.setattr(
            deload, "reactive_decision", lambda *args, **kwargs: _reactive_local()
        )
        header = programme.header(store.connection, "2024-01-15")
    assert header["deload"]["status"] == "active"
    assert header["deload"]["trigger"] == "reactive_local"
    # Standing state: the due event is exposed without any prescription request.
    assert header["deload"]["scheduled"] == {
        "event_id": "scheduled:2024-01-01:2024-01-15",
        "window_starts_on": "2024-01-15",
        "window_ends_on": "2024-01-21",
        "decision": None,
        "decision_id": None,
        "pending": True,
    }
    assert "scheduled deload due 2024-01-15 to 2024-01-21" in header["deload"]["reason"]


def _core_context(*, window: str = "taper", week: int = 5, active=()) -> dict[str, Any]:
    return {
        "schema_version": 25,
        "block_week": week,
        "dup": {
            "cycle_week": 1,
            "plan": [
                {"layer": "main", "scheme_name": "strength"},
                {"layer": "accessory", "scheme_name": "accessory"},
            ],
        },
        "competition_window": window,
        "active_injury_regions": list(active),
        "back_flare": None,
    }


def _stub_deload_preview(monkeypatch) -> None:
    from strength_coach.prescribe import rust_deload

    monkeypatch.setattr(
        rust_deload,
        "deload_preview",
        lambda conn, day: SimpleNamespace(
            applied=None,
            scheduled=None,
            evaluation={"status": "disabled", "trigger": None, "failures": []},
        ),
    )


def test_header_reads_programme_context_from_core_flag_on(monkeypatch) -> None:
    from strength_coach.prescribe import rust_context, top_set

    monkeypatch.setattr(
        rust_context, "read_only_context", lambda conn, day: _core_context()
    )
    _stub_deload_preview(monkeypatch)
    monkeypatch.setattr(
        top_set,
        "competition_window",
        lambda *args, **kwargs: pytest.fail(
            "the flag-on header must not re-derive the competition window in Python"
        ),
    )
    with store_with(competition_date="2024-02-01") as store:
        settings_profile.save(
            store.connection,
            set_values={"rust_resolver.enabled": True},
            effective_from="2000-01-01",
        )
        header = programme.header(store.connection, "2024-01-15")
    assert header["trained_week"] == 5
    assert header["dup"] == {
        "enabled": True,
        "cycle_weeks": 4,
        "cycle_week": 1,
        "main_scheme": "strength",
        "accessory_scheme": "accessory",
    }
    assert header["competition"]["window"] == "taper"
    assert "competition_window" not in header


def test_header_reuses_a_supplied_core_context(monkeypatch) -> None:
    from strength_coach.prescribe import rust_context

    monkeypatch.setattr(
        rust_context,
        "read_only_context",
        lambda conn, day: pytest.fail("the header must reuse the supplied core context"),
    )
    _stub_deload_preview(monkeypatch)
    with store_with() as store:
        settings_profile.save(
            store.connection,
            set_values={"rust_resolver.enabled": True},
            effective_from="2000-01-01",
        )
        header = programme.header(
            store.connection, "2024-01-15", core_context=_core_context()
        )
    assert header["trained_week"] == 5


def test_programme_resource_attributes_core_context_flag_on(monkeypatch) -> None:
    from strength_coach.prescribe import rust_context

    monkeypatch.setattr(
        rust_context, "read_only_context", lambda conn, day: _core_context()
    )
    _stub_deload_preview(monkeypatch)
    with store_with(competition_date="2024-02-01") as store:
        settings_profile.save(
            store.connection,
            set_values={"rust_resolver.enabled": True},
            effective_from="2000-01-01",
        )
        envelope = resources.programme_current(
            store.connection,
            config=enabled_config(),
            clock=FixedClock(day=dt.date(2024, 1, 15)),
        )
    core_method = "strength_coach.prescribe.rust_context.read_only_context"
    assert envelope.facts["trained_week"].method == core_method
    assert envelope.facts["dup"].method == core_method
    assert envelope.facts["competition"].method == core_method
    services = dict(envelope.provenance.services)
    assert core_method in services
    assert "strength_coach.rules.context.trained_week_index" not in services
    assert "strength_coach.prescribe.top_set.competition_window" not in services

"""The read-only view of the store that the prescription core may use.

The engine used to take a SQLite connection and call `queries.*` directly, so its real input
was "whatever the database said when you asked". `StoreView` is the explicit replacement: a
small, documented set of named reads, plus the settings and configuration resolved for one
date. Everything it exposes is a *read*; the core cannot write through it.

It is deliberately not a connection proxy. It has no `execute`, no cursor and no write method, so
code that wants an arbitrary query cannot get one by accident — adding a read means adding a
named method here, which is the review point the boundary needs.

The methods delegate to the existing `queries` and feature modules rather than reimplementing
SQL or arithmetic. That is what keeps this refactor behaviour-preserving: there is one
implementation of each read, and the facade only renames its caller.
"""

from __future__ import annotations

from collections.abc import Collection, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

import pandas as pd

from strength_coach import settings_profile
from strength_coach.features import dwell as dwell_feature
from strength_coach.features import e1rm_calibration as e1rm_calibration_feature
from strength_coach.features import exposure as exposure_feature
from strength_coach.features import high_intensity_exposure as high_intensity_feature
from strength_coach.features import injury_signal as injury_signal_feature
from strength_coach.features import test_cadence as test_cadence_feature
from strength_coach.features import training_day as training_day_feature
from strength_coach.prescribe import constraints as constraints_mod
from strength_coach.prescribe import generated as generated_mod
from strength_coach.prescribe import selection as selection_mod
from strength_coach.prescribe import time_fit as time_fit_mod
from strength_coach.prescribe import volume_budget as volume_budget_mod
from strength_coach.prescribe.inputs import ConfigBundle
from strength_coach.prescribe.resolver_settings import ResolverSettings
from strength_coach.store import queries
from strength_coach.utils import exercises

if TYPE_CHECKING:
    from strength_coach.rules.context import RuleContext
    from strength_coach.settings_profile import FeatureSettings


@dataclass(frozen=True)
class StoreView:
    """Named reads and resolved settings for one build date.

    `config`, `features`, `resolver_settings` and `budget` are resolved once, here, so a build
    that reads them repeatedly reads the same values and pays for them once.
    """

    conn: Any
    for_date: str
    config: ConfigBundle
    features: FeatureSettings
    resolver_settings: ResolverSettings
    budget: volume_budget_mod.BudgetConfig
    #: The exercise taxonomy the build reads. A document build replaces this with the one
    #: rebuilt from its own catalogue, so no file is read.
    taxonomy: exercises.Taxonomy | None = None

    @classmethod
    def from_connection(
        cls,
        conn,
        for_date: str,
        *,
        config: ConfigBundle | None = None,
        features: FeatureSettings | None = None,
        budget: volume_budget_mod.BudgetConfig | None = None,
        taxonomy: exercises.Taxonomy | None = None,
    ) -> StoreView:
        """Gather the view's settings from the store, reading the config directory once.

        `features` and `budget` are optional precomputed inputs. A caller that already resolved
        them (the resolver's candidate evaluations, the programme forecast) passes them so the
        build does not resolve the same settings again for every candidate.
        """
        from strength_coach.prescribe.gather import load_config_bundle

        bundle = config or load_config_bundle()
        return cls(
            conn=conn,
            for_date=for_date,
            config=bundle,
            features=(
                features
                if features is not None
                else settings_profile.feature_settings(conn, for_date, config=bundle)
            ),
            resolver_settings=ResolverSettings.load(conn, for_date),
            budget=(
                budget
                if budget is not None
                else volume_budget_mod.BudgetConfig.from_document(
                    bundle.volume,
                    bundle.volume_indirect,
                    profile_budget=settings_profile.budget_overrides(conn, for_date),
                )
            ),
            taxonomy=taxonomy if taxonomy is not None else exercises.taxonomy(),
        )

    # --- dated read-throughs -------------------------------------------------

    def athlete_profile(self, *, as_of: str | None = None) -> dict | None:
        return queries.athlete_profile(self.conn, as_of=as_of)

    def athlete_constraints(self, *, as_of: str | None = None) -> list[dict]:
        return queries.athlete_constraints(self.conn, as_of=as_of)

    def exercise_suitability(self, *, as_of: str | None = None) -> Mapping[str, dict]:
        """The latest rating per exercise, dated on or before `as_of`."""
        return queries.exercise_suitability(self.conn, as_of=as_of)

    def sessions(self, *, start: str | None = None, end: str | None = None) -> Any:
        return queries.sessions(self.conn, start=start, end=end)

    def clean_sets(
        self,
        *,
        start: str | None = None,
        end: str | None = None,
        exercise_ids: Sequence[str] | None = None,
    ) -> Any:
        return queries.clean_sets(
            self.conn, start=start, end=end, exercise_ids=exercise_ids,
        )

    def session_clean_sets(self, session_id: str) -> list[dict]:
        return queries.session_clean_sets(self.conn, session_id)

    def volume_exemptions(self, *, start: str, end: str) -> list[dict]:
        return queries.volume_exemptions(self.conn, start=start, end=end)

    def declared_breaks(self) -> list[dict]:
        return queries.declared_breaks(self.conn)

    def e1rm_override(self, exercise_id: str, on_date: str) -> dict | None:
        return queries.e1rm_override(self.conn, exercise_id, on_date)

    def e1rm_override_by_id(self, override_id: int) -> dict | None:
        return queries.e1rm_override_by_id(self.conn, override_id)

    def latest_region_symptom(self, on_or_before: str, *, region: str) -> dict | None:
        return queries.latest_region_symptom(self.conn, on_or_before, region=region)

    def dated_state(self):
        """The point-in-time context fields as they stood on this date."""
        from strength_coach.rules.context import dated_state_from_store

        return dated_state_from_store(self, self.for_date)

    def last_session_before(self, *, before: str) -> str | None:
        """The most recent non-voided session date strictly before `before`."""
        return queries.last_session_before(self.conn, before=before)

    def session_dates(self, *, start: str, end: str) -> list[str]:
        """Non-voided session dates in [start, end], ascending."""
        return queries.session_dates_between(self.conn, start=start, end=end)

    def measured_override_dates(self, start: str, end: str) -> list[str]:
        """Effective dates of test-derived e1RM overrides in [start, end]."""
        return queries.measured_override_dates(self.conn, start=start, end=end)

    def break_weeks(self, start: str, end: str) -> set[tuple[int, int]]:
        """Declared-break weeks in the window, which do not count as trained."""
        from strength_coach.features import breaks

        return breaks.break_weeks(self.conn, start, end)

    def e1rm_overrides(self) -> list[dict]:
        """Every override row, newest first within each lift."""
        return queries.e1rm_overrides(self.conn)

    def high_intensity_exposures(self, *, end: str | None = None, days: int = 7) -> list[dict]:
        return queries.high_intensity_exposures(self.conn, end=end, days=days)

    def training_days(
        self,
        *,
        start: str | None = None,
        end: str | None = None,
        include_voided: bool = False,
        with_exercises: bool = True,
    ) -> list[dict]:
        return training_day_feature.group(
            self.conn,
            start=start,
            end=end,
            include_voided=include_voided,
            with_exercises=with_exercises,
        )

    def dwell_counts(self) -> dict[str, int]:
        """The current dwell cycle counter for every exercise that has one."""
        return dwell_feature.counts(self.conn)

    def last_used(self, *, before_date: str) -> dict[str, str]:
        """Most recent working date per exercise, strictly before `before_date`."""
        rows = self.conn.execute(
            """
            SELECT exercise_id, MAX(occurred_on) AS last_used
              FROM clean_set
             WHERE occurred_on < ? AND is_working_set = 1
             GROUP BY exercise_id
            """,
            (str(before_date),),
        ).fetchall()
        return {
            str(row["exercise_id"]): str(row["last_used"])
            for row in rows
            if row["last_used"] is not None
        }

    def choice_history(self, session_type: str, before_date: str) -> list[dict[int, str]]:
        """Recent session choices, newest first, merged by date.

        A completed workout is the performed record for its date. A prescription supplies the
        fallback only when no completed workout exists for that same date, so a plan and its
        performed session are never counted twice.
        """
        by_date: dict[str, dict[int, str]] = {}
        completed_dates: set[str] = set()
        for row in queries.completed_workout_plans(
            self.conn, session_type=session_type, before_date=before_date,
        ):
            mapping = generated_mod.plan_mapping(row["plan_json"])
            date = str(row["for_date"])
            completed_dates.add(date)
            if mapping and date not in by_date:
                by_date[date] = mapping

        grouped: dict[str, tuple[str, dict[int, str]]] = {}
        for row in queries.prescription_item_history(
            self.conn, session_type=session_type, before_date=before_date,
        ):
            prescription = str(row["prescription_id"])
            date = str(row["for_date"])
            if prescription not in grouped:
                grouped[prescription] = (date, {})
            grouped[prescription][1][int(row["order_index"])] = str(row["exercise_id"])
        prescription_by_date: dict[str, dict[int, str]] = {}
        for date, mapping in grouped.values():
            if mapping and date not in prescription_by_date:
                prescription_by_date[date] = mapping
        for date, mapping in prescription_by_date.items():
            if date not in completed_dates:
                by_date[date] = mapping
        return [by_date[date] for date in sorted(by_date, reverse=True)]

    def previous_choices(
        self, *, session_type: str, before_date: str, slot_ids: tuple[str, ...] = (),
    ) -> dict[int, str]:
        """Exercise performed in each slot of the last completed session of this type."""
        from strength_coach.prescribe import role_quality as role_quality_mod

        return role_quality_mod.previous_choices(
            self.conn, session_type=session_type, before_date=before_date, slot_ids=slot_ids,
        )

    def generated_snapshot(self, prescription_id: str | None) -> dict[str, Any] | None:
        return generated_mod.snapshot_for_prescription(self.conn, prescription_id)

    def settings_state(self) -> dict[str, Any]:
        """The resolved settings registry plus the budget snapshot for this date."""
        return settings_profile.state(self.conn, self.for_date)

    def latest_profile_version(self) -> dict[str, Any] | None:
        return settings_profile.latest(self.conn, self.for_date)

    def budget_overrides(self) -> dict[str, Any]:
        return settings_profile.budget_overrides(self.conn, self.for_date)

    @contextmanager
    def snapshot(self) -> Generator[None]:
        """Share clean-set reads across one build; see `queries.clean_sets_snapshot`."""
        with queries.clean_sets_snapshot(self.conn):
            yield

    # --- resolved decisions --------------------------------------------------

    def required_target(self) -> int:
        """The athlete's required maximum session time for this date."""
        return time_fit_mod.required_target_from_store(self, self.for_date)

    def injury_signal(self, ramp_week: int | None = None) -> injury_signal_feature.InjurySignal:
        return injury_signal_feature.compute(
            self.conn, self.for_date, ramp_week=ramp_week,
        )

    def exposure_status(self) -> Any:
        return high_intensity_feature.status(
            self.conn, self.for_date, config=self.features.exposure,
        )

    def test_cadence_status(self) -> Any:
        return test_cadence_feature.status(
            self.conn, self.for_date, config=self.features.test_cadence,
        )

    def e1rm_factors(self, *, window_days: int) -> Mapping[str, Any]:
        return e1rm_calibration_feature.factors(
            self.conn,
            self.for_date,
            window_days=window_days,
            config=self.features.calibration,
            decay_config=self.features.decay,
        )

    def selection(self, context: RuleContext, session_type: str) -> Any:
        """Rank variant slots through this view; the engine decides whether to apply."""
        return selection_mod.select_from_store(self, context, session_type)

    def constraints(self, exercise_ids: Collection[str]) -> Any:
        return constraints_mod.evaluate_from_store(
            self, list(exercise_ids), as_of=self.for_date,
        )

    def exposure_report(self) -> exposure_feature.ExposureReport:
        """The descriptive acute:chronic report, from the injected exposure document."""
        config = exposure_feature.ExposureConfig.from_document(self.config.exposure_ratio)
        return exposure_feature.compute(self.conn, self.for_date, config)


__all__ = ["StoreView", "DocumentView"]


@dataclass(frozen=True)
class DocumentView:
    """A `StoreView` whose reads come from an input document instead of a database.

    The build path was converted to read through a view, so the seam it uses is already
    narrow. This is the second implementation of that seam: same method names, same return
    shapes, but every value comes from `PrescriptionInputs` and `DerivedInputs`.

    It exists so `build_from_inputs` can run with no connection at all. The two reads that
    still cannot be served this way raise rather than guess:

    - `session_clean_sets()`: the document does not carry per-session set rows; the role-quality
      previous-choice preview stays on the adapter path.
    - `generated_snapshot()`: the document carries no stored prescription rows.

    `conn` is `None` by construction. Anything that reaches for it is a bug this type is
    meant to surface, not a shortcut it should quietly support.
    """

    conn: Any
    for_date: str
    config: ConfigBundle
    features: Any
    resolver_settings: ResolverSettings
    budget: volume_budget_mod.BudgetConfig
    derived: Any
    dated: Any = None
    taxonomy: exercises.Taxonomy | None = None

    def __post_init__(self) -> None:
        # The whole point of this type: a document build cannot reach a database. Holding a
        # connection here would let one read silently succeed and hide the leak.
        if self.conn is not None:
            raise ValueError("a DocumentView must not hold a connection")

    @classmethod
    def from_inputs(
        cls, inputs: Any, *, taxonomy: exercises.Taxonomy | None = None,
    ) -> DocumentView:
        """Build the view from an input document and its derived block.

        `taxonomy` lets a caller that already parsed it share the instance; otherwise it is
        rebuilt from the document's catalogue, so the view never falls back to the process
        taxonomy for a documented build.
        """
        from strength_coach import settings_profile

        if inputs.derived is None:
            raise ValueError("a document view needs the derived block")
        if taxonomy is None:
            taxonomy = exercises.Taxonomy.from_document(
                inputs.catalogue.taxonomy,
                inputs.catalogue.overrides.get("taxonomy") or {},
            )
        profile = inputs.profile
        features = settings_profile.features_from_documents(
            profile.values,
            profile.overrides,
            inputs.config,
            profile_id=profile.profile_id,
        )
        return cls(
            conn=None,
            for_date=inputs.for_date,
            config=inputs.config,
            features=features,
            resolver_settings=ResolverSettings.from_values(profile.values),
            budget=volume_budget_mod.BudgetConfig.from_document(
                inputs.config.volume,
                inputs.config.volume_indirect,
                profile_budget=_budget_overrides(profile.overrides),
            ),
            derived=inputs.derived,
            dated=inputs.dated,
            taxonomy=taxonomy,
        )

    # --- dated read-throughs, served from the document -----------------------

    def dated_state(self):
        """The point-in-time fields carried by the document, not re-derived."""
        from strength_coach.rules.context import DatedState

        return DatedState(
            symptom_flare=self.dated.symptom_flare,
            symptom_level=self.dated.symptom_level,
            symptom_on=self.dated.symptom_on,
            block_week_index=self.dated.block_week_index,
            gap_days=self.dated.gap_days,
        )

    def athlete_profile(self, *, as_of: str | None = None) -> dict | None:
        return self.derived.profile

    def athlete_constraints(self, *, as_of: str | None = None) -> list[dict]:
        return list(self.derived.constraints)

    def exercise_suitability(self, *, as_of: str | None = None) -> Mapping[str, dict]:
        return self.derived.suitability

    def sessions(self, *, start: str | None = None, end: str | None = None) -> Any:
        return _slice_sessions(self.derived.sessions, start=start, end=end)

    def clean_sets(
        self,
        *,
        start: str | None = None,
        end: str | None = None,
        exercise_ids: Sequence[str] | None = None,
    ) -> Any:
        return _slice_clean_sets(
            self.derived.clean_sets, start=start, end=end, exercise_ids=exercise_ids,
        )

    def session_clean_sets(self, session_id: str) -> list[dict]:
        raise NotImplementedError(
            "the document does not carry per-session set rows; session_clean_sets is a "
            "role-quality read that stays on the adapter path"
        )

    def volume_exemptions(self, *, start: str, end: str) -> list[dict]:
        return [
            row for row in self.derived.volume_exemptions
            if str(start) <= str(row["effective_on"]) <= str(end)
        ]

    def declared_breaks(self) -> list[dict]:
        return list(self.derived.declared_breaks)

    def e1rm_override(self, exercise_id: str, on_date: str) -> Mapping[str, Any] | None:
        from strength_coach.prescribe.inputs import override_in_force

        return override_in_force(
            self.derived.e1rm_overrides, self.derived.e1rm_withdrawals,
            exercise_id, on_date,
        )

    def e1rm_override_by_id(self, override_id: int) -> dict | None:
        for row in self.derived.e1rm_overrides:
            if int(row["override_id"]) == int(override_id):
                return row
        return None

    def latest_region_symptom(self, on_or_before: str, *, region: str) -> dict | None:
        """The carried symptom reading, as a row the dated-state derivation can read.

        The document holds the derived dated state rather than the raw log, so this
        reconstructs the one row that derivation actually uses.
        """
        dated = self.derived.dated
        if dated is None or dated.symptom_level is None:
            return None
        return {
            "level": dated.symptom_level,
            "logged_on": dated.symptom_on,
            "region": region,
        }

    def e1rm_overrides(self) -> list[dict]:
        return list(self.derived.e1rm_overrides)

    def high_intensity_exposures(self, *, end: str | None = None, days: int = 7) -> list[dict]:
        return list(self.derived.high_intensity_exposures)

    def training_days(
        self,
        *,
        start: str | None = None,
        end: str | None = None,
        include_voided: bool = False,
        with_exercises: bool = True,
    ) -> list[dict]:
        return [
            day for day in self.derived.training_days
            if (start is None or str(day["occurred_on"]) >= str(start))
            and (end is None or str(day["occurred_on"]) <= str(end))
        ]

    def dwell_counts(self) -> dict[str, int]:
        return dict(self.derived.dwell_counts)

    def last_used(self, *, before_date: str) -> dict[str, str]:
        return dict(self.derived.last_used)

    def choice_history(self, session_type: str, before_date: str) -> list[dict[int, str]]:
        return list(self.derived.choice_history)

    def previous_choices(
        self, *, session_type: str, before_date: str, slot_ids: tuple[str, ...] = (),
    ) -> dict[int, str]:
        """The performed-slot map gathered for the request this document describes.

        The document carries one session type's history, resolved with the build template's
        slot ids, so this serves replay of that request rather than an arbitrary one. The
        evaluator reads `build_inputs.derived` directly; this accessor exists so a replay tool
        can inspect the same value without reaching into the dataclass.

        The keys are positions in the *configured* template; `template_slot_ids()` is the
        identity a reader needs to remap them onto a resolver-shaped template.
        """
        return dict(self.derived.previous_choices)

    def template_slot_ids(self) -> tuple[str, ...]:
        """The configured template's slot ids, in order, the carried exposure map is keyed by.

        A replay tool that inspects `previous_choices` against a shaped template needs the same
        identity mapping the evaluator applies; this serves it without reaching into the
        dataclass.
        """
        return tuple(self.derived.template_slot_ids)

    def generated_snapshot(self, prescription_id: str | None) -> dict[str, Any] | None:
        raise NotImplementedError("the document carries no prescription rows")

    def settings_state(self) -> dict[str, Any]:
        return self.derived.settings_state

    def latest_profile_version(self) -> dict[str, Any] | None:
        return self.derived.profile

    def budget_overrides(self) -> dict[str, Any]:
        return _budget_overrides(self.derived.profile.get("overrides", {}))

    def last_session_before(self, *, before: str) -> str | None:
        return self.derived.last_session_before

    def session_dates(self, *, start: str, end: str) -> list[str]:
        return list(self.derived.session_dates)

    def measured_override_dates(self, start: str, end: str) -> list[str]:
        return [
            str(row["effective_from"]) for row in self.derived.e1rm_overrides
            if str(row.get("source")) == "measured"
            and str(start) <= str(row["effective_from"]) <= str(end)
        ]

    def break_weeks(self, start: str, end: str) -> set[tuple[int, int]]:
        from strength_coach.features import breaks

        return breaks.break_weeks_from_rows(self.derived.declared_breaks, start, end)

    @contextmanager
    def snapshot(self) -> Generator[None]:
        """No database cache to scope: the document is already one snapshot."""
        yield

    # --- resolved decisions --------------------------------------------------

    def required_target(self) -> int:
        return self.derived.required_minutes

    def injury_signal(self, ramp_week: int | None = None) -> injury_signal_feature.InjurySignal:
        return replace(self.derived.injury_signal, ramp_week=ramp_week)

    def exposure_status(self) -> Any:
        return self.derived.exposure_status

    def test_cadence_status(self) -> Any:
        return self.derived.test_cadence

    def e1rm_factors(self, *, window_days: int) -> Mapping[str, Any]:
        return self.derived.e1rm_factors

    def selection(self, context: RuleContext, session_type: str) -> Any:
        """Rank variant slots from the document's config, dated state and history."""
        return selection_mod.select_from_store(self, context, session_type)

    def constraints(self, exercise_ids: Collection[str]) -> Any:
        return constraints_mod.evaluate_from_records(
            self.derived.constraints,
            self.derived.suitability,
            list(exercise_ids),
            entities=(
                self.taxonomy.entities if self.taxonomy is not None else None
            ),
        )

    def exposure_report(self) -> exposure_feature.ExposureReport:
        return self.derived.exposure_report


def _budget_overrides(overrides: Mapping[str, Any]) -> dict[str, Any]:
    """The stored budget overrides, minus the retired total keys."""
    from strength_coach import settings_profile

    budget = (overrides or {}).get("budget")
    return settings_profile._without_budget_totals(budget) if isinstance(budget, dict) else {}


def _slice_sessions(frame: Any, *, start: str | None, end: str | None) -> Any:
    """The session frame narrowed to a date range, matching `queries.sessions`."""
    if frame is None or frame.empty:
        return frame
    out = frame
    if start is not None:
        out = out[out["occurred_on"] >= pd.Timestamp(start)]
    if end is not None:
        out = out[out["occurred_on"] <= pd.Timestamp(end)]
    return out


def _slice_clean_sets(
    frame: Any, *, start: str | None, end: str | None,
    exercise_ids: Sequence[str] | None,
) -> Any:
    """The clean-set frame narrowed to a date range and exercise set."""
    if frame is None or frame.empty:
        return frame
    out = frame
    if start is not None:
        out = out[out["date"] >= pd.Timestamp(start)]
    if end is not None:
        out = out[out["date"] <= pd.Timestamp(end)]
    if exercise_ids is not None:
        out = out[out["exercise_id"].isin(tuple(exercise_ids))]
    return out

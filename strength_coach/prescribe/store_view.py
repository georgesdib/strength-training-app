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

from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from strength_coach import settings_profile
from strength_coach.features import e1rm_calibration as e1rm_calibration_feature
from strength_coach.features import exposure as exposure_feature
from strength_coach.features import high_intensity_exposure as high_intensity_feature
from strength_coach.features import injury_signal as injury_signal_feature
from strength_coach.features import test_cadence as test_cadence_feature
from strength_coach.prescribe import constraints as constraints_mod
from strength_coach.prescribe import selection as selection_mod
from strength_coach.prescribe import time_fit as time_fit_mod
from strength_coach.prescribe import volume_budget as volume_budget_mod
from strength_coach.prescribe.inputs import ConfigBundle
from strength_coach.prescribe.resolver_settings import ResolverSettings
from strength_coach.store import queries

if TYPE_CHECKING:
    from strength_coach.prescribe.evaluator import FeatureSettings
    from strength_coach.rules.context import RuleContext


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

    @classmethod
    def from_connection(
        cls,
        conn,
        for_date: str,
        *,
        config: ConfigBundle | None = None,
    ) -> StoreView:
        """Gather the view's settings from the store, reading the config directory once."""
        from strength_coach.prescribe.gather import load_config_bundle

        bundle = config or load_config_bundle()
        return cls(
            conn=conn,
            for_date=for_date,
            config=bundle,
            features=settings_profile.feature_settings(conn, for_date, config=bundle),
            resolver_settings=ResolverSettings.load(conn, for_date),
            budget=volume_budget_mod.BudgetConfig.from_document(
                bundle.volume,
                bundle.volume_indirect,
                profile_budget=settings_profile.budget_overrides(conn, for_date),
            ),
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

    @contextmanager
    def snapshot(self) -> Iterator[None]:
        """Share clean-set reads across one build; see `queries.clean_sets_snapshot`."""
        with queries.clean_sets_snapshot(self.conn):
            yield

    # --- resolved decisions --------------------------------------------------

    def required_target(self) -> int:
        """The athlete's required maximum session time for this date."""
        return time_fit_mod.required_target(self.conn, self.for_date)

    def injury_signal(self, ramp_week: int | None = None) -> Any:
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
        return selection_mod.select(self.conn, context, self.for_date, session_type)

    def constraints(self, exercise_ids: Collection[str]) -> Any:
        return constraints_mod.evaluate(
            self.conn, list(exercise_ids), as_of=self.for_date,
        )

    def exposure_report(self) -> exposure_feature.ExposureReport:
        """The descriptive acute:chronic report, from the injected exposure document."""
        config = exposure_feature.ExposureConfig.from_document(self.config.exposure_ratio)
        return exposure_feature.compute(self.conn, self.for_date, config)


__all__ = ["StoreView"]

"""Everything a rule predicate is allowed to look at.

A single immutable context keeps predicates pure: they cannot query, mutate or reach for
global state, so the same rule evaluated twice on the same data gives the same verdict.

`from_store` is the only place rules touch persistence (they import `store`, never the
reverse -- see AGENTS.md §4).
"""

from __future__ import annotations

import datetime as _dt
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

import pandas as pd

from strength_coach.domain import rir
from strength_coach.domain.symptoms import flare_from as _flare_from
from strength_coach.features import breaks as breaks_feature
from strength_coach.features import derived
from strength_coach.store import queries
from strength_coach.utils import exercises


@dataclass(frozen=True)
class History:
    """The enriched training history a context is built from.

    Building it is the expensive part (a query, the derived metrics, the ISO-week column), so
    callers that need several dates — the programme forecast builds twelve — load it once and
    pass it to `RuleContext.from_store`. It is read-only: `until` returns a date-bounded view.
    """

    sets: pd.DataFrame
    sessions: pd.DataFrame

    @classmethod
    def load(cls, conn, *, start: str | None = None,
             end: str | None = None,
             entities: Mapping[str, Mapping[str, Any]] | None = None,
             e1rm_rep_caps: tuple[int, int] | None = None) -> History:
        """Load and enrich training history within the requested date bounds.

        `e1rm_rep_caps` is the profile-resolved (reliable, usable)
        pair; absent, enrichment uses the thresholds-YAML caps.
        """
        return cls._from_reads(
            sets=queries.clean_sets(conn, start=start, end=end),
            sessions=queries.sessions(conn, start=start, end=end),
            entities=entities,
            e1rm_rep_caps=e1rm_rep_caps,
        )

    @classmethod
    def from_store(cls, store, *, start: str | None = None,
                   end: str | None = None,
                   entities: Mapping[str, Mapping[str, Any]] | None = None,
                   e1rm_rep_caps: tuple[int, int] | None = None) -> History:
        """`load`, reading through the store view."""
        config = getattr(store, "config", None)
        defaults = config.settings_defaults if config is not None else None
        return cls._from_reads(
            target_band=rir.committed_target(defaults),
            sets=store.clean_sets(start=start, end=end),
            sessions=store.sessions(start=start, end=end),
            entities=entities,
            e1rm_rep_caps=e1rm_rep_caps,
        )

    @classmethod
    def _from_reads(
        cls,
        *,
        sets: pd.DataFrame,
        sessions: pd.DataFrame,
        entities: Mapping[str, Mapping[str, Any]] | None = None,
        e1rm_rep_caps: tuple[int, int] | None = None,
        target_band: tuple[int, int] | None = None,
    ) -> History:
        """Enrich the two frames; the shared body of `load` and `from_store`."""
        if not sets.empty:
            # Enrichment is required for e1RM (max-single detection) and for the shared
            # velocity/effort fields; it is the same transform the feature layer uses.
            if e1rm_rep_caps is None:
                sets = derived.enrich(sets, entities, target_band=target_band)
            else:
                sets = derived.enrich(
                    sets,
                    entities,
                    max_reliable_reps=e1rm_rep_caps[0],
                    max_usable_reps=e1rm_rep_caps[1],
                    target_band=target_band,
                )
        return cls(sets=_with_iso_week(sets), sessions=sessions)

    def until(self, end: str | None) -> History:
        """The frame as it stood at `end`; the stored history is never mutated."""
        if end is None or self.sets.empty:
            return self
        cutoff = pd.Timestamp(end)
        return History(
            sets=self.sets[self.sets["date"] <= cutoff],
            sessions=(
                self.sessions[self.sessions["occurred_on"] <= cutoff]
                if not self.sessions.empty else self.sessions
            ),
        )


@dataclass(frozen=True)
class DatedState:
    """Everything a context derives from dated state, evaluated as of one date.

    One derivation for `from_store` and `as_of` keeps the point-in-time rule in a single place:
    symptoms, the profile version in force, the declared block's trained-week index and the gap
    since the last session are all read at or before the date, never after it.
    """

    symptom_flare: bool | None
    symptom_level: int | None
    symptom_on: str | None
    block_week_index: int | None
    gap_days: int | None


def dated_state(conn, on_date: str | None) -> DatedState:
    """The dated context fields as they stood on `on_date`; None means nothing is known."""
    if on_date is None:
        return DatedState(None, None, None, None, None)
    return _dated_state(
        on_date,
        profile=lambda: queries.athlete_profile(conn, as_of=on_date),
        symptom=lambda: queries.latest_region_symptom(conn, on_date, region="low_back"),
        last_session=lambda before: queries.last_session_before(conn, before=before),
        session_dates=lambda start, end: queries.session_dates_between(
            conn, start=start, end=end,
        ),
        measured_dates=lambda start, end: _measured_override_dates(conn, start, end),
        break_weeks=lambda start, end: breaks_feature.break_weeks(conn, start, end),
    )


def dated_state_from_store(store, on_date: str | None) -> DatedState:
    """`dated_state`, read through the store view instead of a connection."""
    if on_date is None:
        return DatedState(None, None, None, None, None)
    return _dated_state(
        on_date,
        profile=lambda: store.athlete_profile(as_of=on_date),
        symptom=lambda: store.latest_region_symptom(on_date, region="low_back"),
        last_session=lambda before: store.last_session_before(before=before),
        session_dates=lambda start, end: store.session_dates(start=start, end=end),
        measured_dates=lambda start, end: store.measured_override_dates(start, end),
        break_weeks=lambda start, end: store.break_weeks(start, end),
    )


def _dated_state(
    on_date: str | None,
    *,
    profile,
    symptom,
    last_session,
    session_dates,
    measured_dates,
    break_weeks,
) -> DatedState:
    """The shared point-in-time derivation, from named reads supplied by the caller."""
    if on_date is None:
        return DatedState(None, None, None, None, None)
    # Any timing: a tweak logged during or after a session is evidence for the next build.
    # Reading pre-session rows only let a stale morning zero mask an active flare
    # (DEC-SYMPTOM-07).
    reading = symptom()
    level = int(reading["level"]) if reading is not None else None
    on = str(reading["logged_on"]) if reading is not None else None
    flare = _flare_from(level)
    # The profile is versioned by effective date: the current row would let a later edit change
    # an earlier context (and therefore an earlier ramp week).
    row = profile()
    gap = _gap_days(on_date, last_session=last_session)
    week: int | None = None
    if row and row["block_start_date"]:
        week = _trained_week_index(
            row["block_start_date"], on_date,
            session_dates=session_dates, measured_dates=measured_dates,
            break_weeks=break_weeks,
        )
        # A long break steps the ramp back one stage: rest settles symptoms but does not
        # preserve load tolerance (DEC-CONTINUITY-01).
        if gap is not None and gap >= 56 and week:
            week = max(1, week - 1)
    return DatedState(flare, level, on, week, gap)


@dataclass(frozen=True)
class RuleContext:
    """Read-only facts available to rule evaluation for one prescription."""

    sets: pd.DataFrame
    sessions: pd.DataFrame
    entities: Mapping[str, Mapping[str, Any]]
    # Absent until the manual input exists (Q4). None means "not known", never "no flare".
    symptom_flare: bool | None = None
    symptom_level: int | None = None
    symptom_on: str | None = None
    # Absent until the athlete anchors the block (Q3).
    block_week_index: int | None = None
    # Days since the last stored session, or None when this is the first one.
    gap_days: int | None = None
    # Resolved guarded PRG-SPINE-001 override; None means use the rule's own params.
    spinal_cap: float | None = None
    spinal_costs: Mapping[str, float] | None = None
    spinal_set_factors: Any = None
    spinal_intensity_factors: Any = None
    # Supplied by the prescription engine in phase 5; empty here rather than guessed.
    rep_ranges: Mapping[str, tuple[int, int]] = field(default_factory=dict)
    # Precomputed `weekly_spinal_costs` shape from the derived layer; None uses `sets`.
    derived_weekly: Mapping[str, Mapping[str, Any]] | None = None
    # The e1RM decay document resolved for this build; None falls back to the file for
    # adapter callers. Holding it here keeps the engine's replay arithmetic file-free.
    decay: Any = None
    # Evidence indices, built once from `sets`/`sessions`. Resolving a `set:`/`session:`/
    # `week:`/`day:` citation by scanning the frame each time made rule evaluation scale
    # with history length per reference.
    set_keys: frozenset[tuple[str, int]] = frozenset()
    session_ids: frozenset[str] = frozenset()
    iso_weeks: frozenset[str] = frozenset()
    day_keys: frozenset[str] = frozenset()
    # Memo of `prior_to` views, keyed by (id(sets), for_date). The dict is owned by this
    # context, which keeps `sets` alive, so a frame id cannot be reused while an entry exists.
    # A context built by `prior_to` gets a fresh memo (see the replace call below).
    _prior_views: dict[tuple[int, str], RuleContext] = field(
        default_factory=dict, compare=False, repr=False
    )

    def entity(self, exercise_id: str) -> Mapping[str, Any]:
        """Return taxonomy facts for an exercise, or an empty mapping when unknown."""
        return self.entities.get(str(exercise_id), {})

    def prior_to(self, for_date: str) -> RuleContext:
        """The context as it stood before `for_date`, for a plan on that date.

        A prescription is the plan for its date. If a session is already recorded there, the
        plan is a revision and its recorded sets are the work being revised, not additional
        completed work. Performed-work predicates keep the full context; only the proposed-week
        accounting (MRV, spinal cap, budget) uses this view (DEC-VOLUME-30).
        """
        cache_key = (id(self.sets), str(for_date))
        cached = self._prior_views.get(cache_key)
        if cached is not None:
            return cached
        cutoff = pd.Timestamp(for_date)
        sets = self.sets[self.sets["date"] < cutoff] if not self.sets.empty else self.sets
        sessions = (
            self.sessions[self.sessions["occurred_on"] < cutoff]
            if not self.sessions.empty else self.sessions
        )
        # Synthetic contexts in unit tests carry only the columns a predicate needs. Recompute
        # the evidence indices only when the frame has them; otherwise keep the parent view.
        has_set_keys = {"session_id", "set_id"} <= set(sets.columns)
        set_keys = _set_keys(sets) if has_set_keys else self.set_keys
        session_ids = (
            frozenset(sets["session_id"].astype(str))
            if "session_id" in sets.columns else self.session_ids
        )
        iso_weeks = (
            frozenset(sets["iso_week"].dropna())
            if "iso_week" in sets.columns else self.iso_weeks
        )
        day_keys = _day_keys(sessions, sets)
        view = replace(
            self,
            sets=sets,
            sessions=sessions,
            set_keys=set_keys,
            session_ids=session_ids,
            iso_weeks=iso_weeks,
            day_keys=day_keys,
            _prior_views={},
        )
        self._prior_views[cache_key] = view
        if len(self._prior_views) > 4:
            self._prior_views.pop(next(iter(self._prior_views)))
        return view

    def as_of(self, conn, on_date: str) -> RuleContext:
        """The context as it stood on `on_date`, whatever range the caller loaded.

        Observation on the date counts; anything later is removed. The dated fields are
        re-derived rather than trusted, because a context built to a later end (or from a
        whole-history frame) would otherwise carry a later symptom, block week or profile into
        a retrospective evaluation. Used by exercise selection so the as-of guarantee does not
        depend on how its caller happened to build the context.
        """
        return self._as_of_with_state(dated_state(conn, on_date), on_date)

    def as_of_store(self, store, on_date: str) -> RuleContext:
        """`as_of`, reading the dated fields through the store view.

        The view is bound to one build date. A document view cannot re-derive another date's
        state from its carried snapshot, so a mismatched date raises rather than silently using
        the wrong day's symptom, block week or profile.
        """
        if str(on_date) != str(store.for_date):
            raise ValueError(
                f"the view is bound to {store.for_date}, not {on_date}; create a view for "
                "the selection date"
            )
        return self._as_of_with_state(dated_state_from_store(store, on_date), on_date)

    def _as_of_with_state(self, state: DatedState, on_date: str) -> RuleContext:
        """The shared as-of slice, from the dated fields the caller's view derived."""
        cutoff = pd.Timestamp(on_date)
        sets = (
            self.sets[self.sets["date"] <= cutoff]
            if not self.sets.empty and "date" in self.sets.columns else self.sets
        )
        sessions = (
            self.sessions[self.sessions["occurred_on"] <= cutoff]
            if not self.sessions.empty and "occurred_on" in self.sessions.columns
            else self.sessions
        )
        has_set_keys = {"session_id", "set_id"} <= set(sets.columns)
        return replace(
            self,
            sets=sets,
            sessions=sessions,
            symptom_flare=state.symptom_flare,
            symptom_level=state.symptom_level,
            symptom_on=state.symptom_on,
            block_week_index=state.block_week_index,
            gap_days=state.gap_days,
            set_keys=_set_keys(sets) if has_set_keys else self.set_keys,
            session_ids=(
                frozenset(sets["session_id"].astype(str))
                if "session_id" in sets.columns else self.session_ids
            ),
            iso_weeks=(
                frozenset(sets["iso_week"].dropna())
                if "iso_week" in sets.columns else self.iso_weeks
            ),
            day_keys=_day_keys(sessions, sets),
            _prior_views={},
        )

    @classmethod
    def from_store(
        cls,
        conn,
        *,
        start: str | None = None,
        end: str | None = None,
        symptom_flare: bool | None = None,
        block_week_index: int | None = None,
        rep_ranges: Mapping[str, tuple[int, int]] | None = None,
        history: History | None = None,
        spinal_cap: float | None = None,
        spinal_costs: Mapping[str, float] | None = None,
        spinal_set_factors: Any = None,
        spinal_intensity_factors: Any = None,
        entities: Mapping[str, Mapping[str, Any]] | None = None,
        decay: Any = None,
        e1rm_rep_caps: tuple[int, int] | None = None,
    ) -> RuleContext:
        """Build the context, deriving symptom state and block week when possible.

        `history` lets a caller reuse one enriched frame across several dates (the programme
        forecast does); it is sliced to `end` here, so a shared frame cannot leak future rows.

        Explicit arguments win, which keeps tests able to present a specific state. Otherwise
        the latest logged symptom at or before `end` is used, and the block week is measured
        from the declared `block_start_date` — never inferred.
        """
        if history is None:
            history = History.load(conn, start=start, end=end, e1rm_rep_caps=e1rm_rep_caps)
        return cls._from_history(
            history,
            end=end,
            state=dated_state(conn, end),
            symptom_flare=symptom_flare,
            block_week_index=block_week_index,
            rep_ranges=rep_ranges,
            spinal_cap=spinal_cap,
            spinal_costs=spinal_costs,
            spinal_set_factors=spinal_set_factors,
            spinal_intensity_factors=spinal_intensity_factors,
            entities=entities,
            decay=decay,
        )

    @classmethod
    def from_view(
        cls,
        store,
        *,
        start: str | None = None,
        end: str | None = None,
        symptom_flare: bool | None = None,
        block_week_index: int | None = None,
        rep_ranges: Mapping[str, tuple[int, int]] | None = None,
        history: History | None = None,
        spinal_cap: float | None = None,
        spinal_costs: Mapping[str, float] | None = None,
        spinal_set_factors: Any = None,
        spinal_intensity_factors: Any = None,
        entities: Mapping[str, Mapping[str, Any]] | None = None,
        decay: Any = None,
        e1rm_rep_caps: tuple[int, int] | None = None,
    ) -> RuleContext:
        """`from_store`, reading through the store view instead of a connection."""
        if history is None:
            history = History.load(store.conn, start=start, end=end, e1rm_rep_caps=e1rm_rep_caps)
        return cls._from_history(
            history,
            end=end,
            state=dated_state_from_store(store, end),
            symptom_flare=symptom_flare,
            block_week_index=block_week_index,
            rep_ranges=rep_ranges,
            spinal_cap=spinal_cap,
            spinal_costs=spinal_costs,
            spinal_set_factors=spinal_set_factors,
            spinal_intensity_factors=spinal_intensity_factors,
            entities=entities,
            decay=decay,
        )

    @classmethod
    def _from_history(
        cls,
        history: History,
        *,
        end: str | None,
        state: DatedState,
        symptom_flare: bool | None,
        block_week_index: int | None,
        rep_ranges: Mapping[str, tuple[int, int]] | None,
        spinal_cap: float | None,
        spinal_costs: Mapping[str, float] | None,
        spinal_set_factors: Any = None,
        spinal_intensity_factors: Any = None,
        entities: Mapping[str, Mapping[str, Any]] | None = None,
        decay: Any = None,
        e1rm_rep_caps: tuple[int, int] | None = None,
    ) -> RuleContext:
        """The shared assembly, from one enriched history and one dated state."""
        scoped = history.until(end)
        sets = scoped.sets
        sessions_frame = scoped.sessions
        if symptom_flare is None:
            symptom_flare = state.symptom_flare
        if block_week_index is None:
            block_week_index = state.block_week_index

        return cls(
            sets=sets,
            sessions=sessions_frame,
            entities=(
                entities if entities is not None else exercises.taxonomy().entities
            ),
            decay=decay,
            symptom_flare=symptom_flare,
            symptom_level=state.symptom_level,
            symptom_on=state.symptom_on,
            block_week_index=block_week_index,
            gap_days=state.gap_days,
            spinal_cap=spinal_cap,
            spinal_costs=spinal_costs,
            spinal_set_factors=spinal_set_factors,
            spinal_intensity_factors=spinal_intensity_factors,
            rep_ranges=rep_ranges or {},
            set_keys=_set_keys(sets),
            session_ids=frozenset(sets["session_id"].astype(str)) if not sets.empty
            else frozenset(),
            iso_weeks=frozenset(sets["iso_week"].dropna()) if "iso_week" in sets
            else frozenset(),
            day_keys=_day_keys(sessions_frame, sets),
        )


def _set_keys(sets: pd.DataFrame) -> frozenset[tuple[str, int]]:
    if sets.empty:
        return frozenset()
    return frozenset(zip(sets["session_id"].astype(str), sets["set_id"].astype(int), strict=False))


def _day_keys(sessions: pd.DataFrame, sets: pd.DataFrame) -> frozenset[str]:
    """The evidence dates `day:` references name, from sessions or (when absent) sets."""
    if not sessions.empty and "occurred_on" in sessions.columns:
        return frozenset(str(day)[:10] for day in sessions["occurred_on"].dropna())
    if sets.empty or "date" not in sets.columns:
        return frozenset()
    return frozenset(str(day)[:10] for day in sets["date"].dropna())


def _with_iso_week(sets: pd.DataFrame) -> pd.DataFrame:
    """Attach ISO year-week once, because several rule helpers group by it.

    `%G-W%V` is the vectorised equivalent of registry.iso_week, which is the unit `week:`
    evidence references use and the bucket the weekly spinal cap counts.
    """
    if sets.empty or "iso_week" in sets.columns:
        return sets
    # Formatting dates is slow, and every set of a training day shares one.
    days = pd.Series(sets["date"].unique())
    weeks = dict(zip(days, days.dt.strftime("%G-W%V"), strict=True))
    return sets.assign(iso_week=sets["date"].map(weeks))


def flare_from(level: int | None) -> bool | None:
    """Whether a symptom reading counts as a flare.

    Re-exported from `domain.symptoms` so callers keep one import path and the definition
    cannot drift between the rule context and the injury signal.
    """
    return _flare_from(level)


def _gap_days(on_date: str | None, *, last_session) -> int | None:
    """Days since the last session before `on_date`, from the supplied read."""
    if on_date is None:
        return None
    latest = last_session(on_date)
    if latest is None:
        return None
    last = _dt.date.fromisoformat(str(latest)[:10])
    when = _dt.date.fromisoformat(str(on_date)[:10])
    return max(0, (when - last).days)


def trained_week_index(conn, start: str, on_date: str) -> int | None:
    """Weeks with at least one session (or measured test) since the anchor.

    Calendar weeks would let a missed week advance the DUP cycle and the ramp; the athlete
    asked for the opposite (DEC-CONTINUITY-01). A test week counts as a trained week.
    """
    try:
        first = _dt.date.fromisoformat(str(start)[:10])
        when = _dt.date.fromisoformat(str(on_date)[:10])
    except ValueError:
        return None
    if when < first:
        return None

    return _trained_week_index(
        str(first), str(when),
        session_dates=lambda a, b: queries.session_dates_between(
            conn, start=a, end=b,
        ),
        measured_dates=lambda a, b: _measured_override_dates(conn, a, b),
        break_weeks=lambda a, b: breaks_feature.break_weeks(conn, a, b),
    )


def _measured_override_dates(conn, start: str, end: str) -> list[str]:
    """Effective dates of test-derived overrides in [start, end]."""
    return [
        str(row["effective_from"])
        for row in conn.execute(
            "SELECT effective_from FROM e1rm_override "
            "WHERE source = 'measured' AND effective_from >= ? AND effective_from <= ?",
            (str(start), str(end)),
        )
    ]


def _trained_week_index(
    start: str, on_date: str, *, session_dates, measured_dates, break_weeks,
) -> int | None:
    """The shared trained-week count, from named reads supplied by the caller."""
    try:
        first = _dt.date.fromisoformat(str(start)[:10])
        when = _dt.date.fromisoformat(str(on_date)[:10])
    except ValueError:
        return None
    if when < first:
        return None

    weeks: set[tuple[int, int]] = set()
    for value in session_dates(str(first), str(when)):
        try:
            day = _dt.date.fromisoformat(str(value)[:10])
        except ValueError:
            continue
        iso = day.isocalendar()
        weeks.add((iso[0], iso[1]))
    for value in measured_dates(str(first), str(when)):
        try:
            day = _dt.date.fromisoformat(str(value)[:10])
        except ValueError:
            continue
        iso = day.isocalendar()
        weeks.add((iso[0], iso[1]))
    # A declared break freezes its weeks even when training happened in them: a test or deload
    # week must not advance the DUP cycle or the erector ramp (DEC-CONTINUITY-04).
    weeks -= break_weeks(str(first), str(when))
    return max(1, len(weeks))


def block_week(start: str, on_date: str) -> int | None:
    """Week index of the declared block, 1-based; None before it starts."""
    try:
        first = _dt.date.fromisoformat(str(start))
        when = _dt.date.fromisoformat(str(on_date))
    except ValueError:
        return None
    if when < first:
        return None
    return (when - first).days // 7 + 1

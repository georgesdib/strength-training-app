"""Advisory exercise selection for variant slots (roadmap §4.15).

Only the variants already configured for a slot are candidates. The score is transparent; it
shows whether a different variant looks better given recent stress, rotation and preference.
This module only ranks and suggests. Applying one substitution under `MOD-SELECT-001` and
rebuilding the item is the engine's job.

The selector reads its facts through `StoreView`, which is implemented by both the live store
and a prepared input document. It therefore needs no connection, file or clock of its own.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pandas as pd

from strength_coach.domain.athlete_state import suitability_values
from strength_coach.features import injury_signal, recent_stress
from strength_coach.prescribe import selection_tax, templates
from strength_coach.rules import RuleContext
from strength_coach.utils import config_io, exercises

if TYPE_CHECKING:
    from strength_coach.prescribe.store_view import DocumentView, StoreView


@dataclass(frozen=True)
class ComparisonConfig:
    """A/B/C classification for a current -> candidate substitution."""

    default_class: str = "B"
    load_basis: Mapping[str, str] = field(default_factory=dict)
    pair_classes: Mapping[frozenset[str], str] = field(default_factory=dict)
    source_path: Path = Path()

    @classmethod
    def from_document(
        cls, raw: Mapping[str, Any] | None, *, source: Path | None = None,
    ) -> ComparisonConfig:
        """Build from an already-parsed document.

        The core-boundary path uses this: the document is part of the input, so the engine never
        reads a file. `load` delegates here so the two paths cannot validate differently.
        """
        raw = raw or {}
        default = str(raw.get("default_class", "B")).upper()
        if default not in {"A", "B", "C"}:
            raise ValueError(f"default_class must be A/B/C, got {default!r}")
        load_basis: dict[str, str] = {}
        for basis, ids in (raw.get("load_basis") or {}).items():
            for exercise_id in ids or ():
                load_basis[str(exercise_id)] = str(basis)
        pair_classes: dict[frozenset[str], str] = {}
        for klass, pairs in (raw.get("pairs") or {}).items():
            name = str(klass).upper()
            if name not in {"A", "B", "C"}:
                raise ValueError(f"pair class must be A/B/C, got {klass!r}")
            for pair in pairs or ():
                if len(pair) != 2:
                    raise ValueError("each comparability pair needs two exercise ids")
                pair_classes[frozenset((str(pair[0]), str(pair[1])))] = name
        return cls(default_class=default, load_basis=load_basis,
                   pair_classes=pair_classes, source_path=source or Path())

    @classmethod
    def load(cls, path: str | Path | None = None) -> ComparisonConfig:
        source = (
            config_io.document_path("selection_comparability") if path is None else Path(path)
        )
        if not source.exists():
            return cls(source_path=source)
        raw, _loaded = config_io.load_yaml("selection_comparability", source)
        return cls.from_document(raw or {}, source=source)

    def classify(self, current: str, candidate: str) -> tuple[str, str]:
        if current == candidate:
            return "A", "same exercise"
        pair = frozenset((current, candidate))
        if pair in self.pair_classes:
            klass = self.pair_classes[pair]
            if klass == "C":
                return "C", "configured as a different lift/load basis"
            if klass == "B":
                return "B", "near-comparable; confirmation required"
            return "A", "configured as load-comparable"
        left = self.load_basis.get(current)
        right = self.load_basis.get(candidate)
        if left and right and left != right:
            return "C", f"different load basis ({left} -> {right})"
        return self.default_class, "same load basis; confirmation required"


@dataclass(frozen=True)
class SelectionConfig:
    """Weights and time window used to rank configured exercise candidates."""

    weights: Mapping[str, float]
    rotation_days: float
    injury_penalty: float
    source_path: Path = Path()

    @classmethod
    def from_document(
        cls, raw: Mapping[str, Any] | None, *, source: Path | None = None,
    ) -> SelectionConfig:
        """Build from an already-parsed document.

        The core-boundary path uses this: the document is part of the input, so the engine never
        reads a file. `load` delegates here so the two paths cannot validate differently.
        """
        raw = raw or {}
        weights = {key: float(value) for key, value in (raw.get("weights") or {}).items()}
        total = sum(weights.values()) or 1.0
        return cls(
            weights={key: value / total for key, value in weights.items()},
            rotation_days=float(raw.get("rotation_days", 28)),
            injury_penalty=float(raw.get("injury_penalty", 0.15)),
            source_path=source or Path(),
        )

    @classmethod
    def load(cls, path: str | Path | None = None) -> SelectionConfig:
        raw, source = config_io.load_yaml("selection", path)
        return cls.from_document(raw or {}, source=source)


def _catalogue(
    raw: Mapping[str, Any] | None,
) -> dict[str, dict[str, tuple[str, ...]]]:
    """The per-session variant additions carried by the variants document."""
    raw = raw or {}
    return {
        str(day): {
            str(slot): tuple(str(item) for item in items)
            for slot, items in (slots or {}).items()
        }
        for day, slots in (raw.get("slots") or {}).items()
    }


@dataclass(frozen=True)
class HistoryContext:
    """Display-only own-history context. Never enters the selection score."""

    latest_e1rm: float | None
    prior_median: float | None
    ratio: float | None
    n: int
    window_days: int
    status: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "latest_e1rm": None if self.latest_e1rm is None else round(self.latest_e1rm, 2),
            "prior_median": None if self.prior_median is None else round(self.prior_median, 2),
            "ratio": None if self.ratio is None else round(self.ratio, 3),
            "n": self.n,
            "window_days": self.window_days,
            "status": self.status,
        }


@dataclass(frozen=True)
class Candidate:
    """One exercise option with its score, explanation, comparability, and history context."""

    exercise_id: str
    score: float
    reasons: tuple[str, ...]
    comparison_class: str
    comparison_reason: str
    history_context: HistoryContext | None = None
    tax: selection_tax.Tax | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "exercise_id": self.exercise_id,
            "score": round(self.score, 3),
            "reasons": list(self.reasons),
            "comparison_class": self.comparison_class,
            "comparison_reason": self.comparison_reason,
            "history_context": (
                self.history_context.as_dict() if self.history_context else None
            ),
            "tax": self.tax.as_dict() if self.tax else None,
        }


@dataclass(frozen=True)
class SlotSelection:
    """Selection result for one slot, including confirmation and safety metadata."""

    slot_id: str
    current: str
    suggested: str
    changed: bool
    source: str                 # python | llm | none
    reason: str
    candidates: tuple[Candidate, ...]
    comparison_class: str
    requires_confirmation: bool
    trigger: str = "none"
    safety_blocked: bool = False
    tax_reason: str | None = None
    current_tax: dict[str, int] | None = None
    candidate_tax: dict[str, int] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "slot_id": self.slot_id,
            "current": self.current,
            "suggested": self.suggested,
            "changed": self.changed,
            "source": self.source,
            "reason": self.reason,
            "candidates": [candidate.as_dict() for candidate in self.candidates],
            "comparison_class": self.comparison_class,
            "requires_confirmation": self.requires_confirmation,
            "trigger": self.trigger,
            "safety_blocked": self.safety_blocked,
            "tax_reason": self.tax_reason,
            "current_tax": self.current_tax,
            "candidate_tax": self.candidate_tax,
            "applied": False,
            "blocked_reason": None,
        }


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, value))


def _current(slot: templates.Slot, context) -> str:
    latest: tuple[Any, str] | None = None
    for exercise_id in slot.exercises:
        history = context.sets[context.sets["exercise_id"] == exercise_id]
        if history.empty:
            continue
        when = history["date"].max()
        if latest is None or when > latest[0]:
            latest = (when, exercise_id)
    return latest[1] if latest else slot.exercises[0]


def _preference(exercise_id: str, suitability: Mapping[str, Mapping[str, Any]]) -> float:
    if exercise_id not in suitability:
        return 0.5
    flags = suitability_values(suitability.get(exercise_id))
    if not flags["can_do"] or flags["feels_bad"]:
        return 0.0
    return 1.0 if flags["will_do"] else 0.5


def _history_context(
    context, exercise_id: str, entities: Mapping[str, Mapping[str, Any]],
    window_days: int = 84,
) -> HistoryContext:
    """Own-history e1RM context only; deliberately not a weakness score.

    It compares the latest best e1RM with the median of that lift's own earlier
    observations. No parent ratio, no population norm, no ranking effect.
    """
    history = context.sets[
        context.sets["exercise_id"].isin(
            exercises.history_equivalents(exercise_id, entities)
        )
    ]
    if history.empty or "e1rm_kg" not in history.columns:
        return HistoryContext(None, None, None, 0, window_days, "insufficient")
    working = history[history["e1rm_kg"].notna()].copy()
    if "is_working_set" in working.columns:
        working = working[working["is_working_set"].astype(bool)]
    if working.empty:
        return HistoryContext(None, None, None, 0, window_days, "insufficient")
    by_date = working.groupby("date", as_index=False)["e1rm_kg"].max().sort_values("date")
    latest = float(by_date["e1rm_kg"].iloc[-1])
    latest_date = pd.Timestamp(by_date["date"].iloc[-1])
    prior = by_date[
        (by_date["date"] < latest_date)
        & (by_date["date"] >= latest_date - pd.Timedelta(days=window_days))
    ]
    if len(prior) < 4:
        return HistoryContext(latest, None, None, int(len(prior)), window_days, "insufficient")
    median = float(prior["e1rm_kg"].median())
    ratio = latest / median if median else None
    if ratio is None:
        status = "insufficient"
    elif ratio < 0.95:
        status = "below own recent median"
    elif ratio > 1.05:
        status = "above own recent median"
    else:
        status = "near own recent median"
    return HistoryContext(latest, median, ratio, int(len(prior)), window_days, status)


def _light_context(
    store: StoreView | DocumentView, exercise_ids: tuple[str, ...],
    entities: Mapping[str, Mapping[str, Any]],
) -> RuleContext:
    """Only the candidate history is needed; loading the full enriched log made the UI slow.

    The frame is bounded by the view's date like every other context: an unbounded load let sets
    and variants performed after a historical evaluation date decide that date's current
    variant, rotation and history context.
    """
    sets = store.clean_sets(end=store.for_date, exercise_ids=exercise_ids)
    sessions = store.sessions(end=store.for_date)
    return RuleContext(
        sets=sets,
        sessions=sessions,
        entities=entities,
        block_week_index=None,
    )


def _rank_candidates(
    context,
    slot,
    candidate_ids: list[str],
    *,
    comparison,
    include_different: bool,
    vetoed: set[str],
    suitability,
    stress,
    stress_cfg,
    cfg,
    taxes,
    active_regions,
    entities: Mapping[str, Mapping[str, Any]],
) -> tuple[str, tuple[Candidate, ...], set[str]]:
    """Score every eligible variant for one slot and return the ranked candidates.

    Comparability filters run first: a class-C substitute is only listed when the caller asked
    for it, a vetoed lift is never offered, and a "would not do" rating removes the lift.
    Fatigue stays neutral because the model was rejected as a predictor (DEC-FFM-04); readiness
    is excluded and the remaining weights are renormalised (DEC-READINESS-25), so the score
    stays on the same 0-1 scale and the injury penalty keeps its meaning.
    """
    current = _current(slot, context)
    linked = set().union(*active_regions.values()) if active_regions else set()
    candidates: list[Candidate] = []
    for exercise_id in candidate_ids:
        comparison_class, comparison_reason = comparison.classify(current, exercise_id)
        if comparison_class == "C" and not include_different:
            continue
        if exercise_id in vetoed:
            continue
        if not _preference(exercise_id, suitability):
            continue
        stress_entry = stress.get(exercise_id)
        stress_score = 0.5
        if stress_entry is not None:
            stress_score = _clamp(1.0 - stress_entry.decayed_sets / stress_cfg.high_decayed_sets)
        history = context.sets[
            context.sets["exercise_id"].isin(
                exercises.history_equivalents(exercise_id, entities)
            )
        ]
        days_since = (
            (context.sets["date"].max() - history["date"].max()).days
            if not history.empty else cfg.rotation_days
        )
        rotation = _clamp(float(days_since) / cfg.rotation_days)
        preference = _preference(exercise_id, suitability)
        fatigue = 0.5
        weights = dict(cfg.weights)
        total_weight = sum(weights.values()) or 1.0
        score = (
            weights.get("stress", 0.25) * stress_score
            + weights.get("rotation", 0.20) * rotation
            + weights.get("preference", 0.10) * preference
            + weights.get("fatigue", 0.10) * fatigue
        ) / total_weight
        if exercise_id in linked:
            score -= cfg.injury_penalty
        reasons = [
            f"recent stress {stress_entry.status if stress_entry else 'unknown'}",
            f"rotation {days_since}d",
            f"preference {preference:.1f}",
            "fatigue not used (diagnostic rejected)",
        ]
        candidates.append(Candidate(
            exercise_id, _clamp(score), tuple(reasons),
            comparison_class, comparison_reason,
            _history_context(context, exercise_id, entities),
            taxes.for_exercise(exercise_id),
        ))
    ranked = tuple(sorted(candidates, key=lambda c: (-c.score, c.exercise_id)))
    return current, ranked, linked


def _protective_suggestion(
    slot,
    ranked: tuple[Candidate, ...],
    current: str,
    *,
    current_tax,
    linked: set[str],
    active_regions,
    symptom_flare: bool,
) -> tuple[str, str, str, str | None, dict[str, Any] | None, str, bool]:
    """Choose the suggested variant, preferring a lower-tax lift when a symptom triggers.

    A symptom or active region can ask for a protective substitution, but only a same-class
    candidate with lower tax is eligible, and never one that loads the linked region; with no
    such candidate the current lift is kept and the reason says so. A score tie keeps the
    current variant, so the suggestion is stable across identical inputs.
    """
    symptom_trigger = bool(
        (symptom_flare and current_tax is not None and current_tax.high)
        or (current in linked and current_tax is not None)
    )
    trigger = "symptom" if symptom_trigger else "none"
    trigger_reason = (
        "symptom/active-region protective suggestion" if symptom_trigger else ""
    )
    suggested = ranked[0].exercise_id
    source = "python"
    reason = "highest deterministic score"
    tax_reason = None
    candidate_tax = None
    if trigger != "none":
        eligible = []
        for candidate in ranked:
            if candidate.exercise_id == current:
                continue
            if candidate.comparison_class not in {"A", "B"}:
                continue
            if symptom_trigger and candidate.exercise_id in linked:
                continue
            lower, why = selection_tax.lower_tax(
                current_tax, candidate.tax, essential=bool(slot.essential),
            )
            if lower:
                eligible.append((candidate, why))
        if eligible:
            suggested, tax_reason = eligible[0][0].exercise_id, eligible[0][1]
            candidate_tax = eligible[0][0].tax.as_dict()
            reason = f"{trigger_reason}; {tax_reason}"
        else:
            suggested = current
            reason = f"{trigger_reason}; no lower-tax same-pattern candidate"
            tax_reason = "no lower-tax candidate"
        source = "python"
    if suggested != current:
        top = next(c for c in ranked if c.exercise_id == suggested)
        current_c = next((c for c in ranked if c.exercise_id == current), None)
        if current_c is not None and abs(top.score - current_c.score) < 1e-9:
            suggested = current
            reason = "tie; keep the current variant"
    return suggested, source, reason, tax_reason, candidate_tax, trigger, symptom_trigger


def select(
    conn,
    context: RuleContext | None,
    on_date: str,
    session_type: str,
    *,
    config: SelectionConfig | None = None,
    include_different: bool = False,
    comparability: ComparisonConfig | None = None,
) -> list[SlotSelection]:
    """Adapter: rank variants through a live `StoreView` for `on_date`.

    Callers that already hold a view, including a document build, call `select_from_store`
    directly so they read the same configuration and dated state as the build.
    """
    from strength_coach.prescribe.store_view import StoreView

    return select_from_store(
        StoreView.from_connection(conn, on_date),
        context,
        session_type,
        config=config,
        include_different=include_different,
        comparability=comparability,
    )


def select_from_store(
    store: StoreView | DocumentView,
    context: RuleContext | None,
    session_type: str,
    *,
    config: SelectionConfig | None = None,
    include_different: bool = False,
    comparability: ComparisonConfig | None = None,
) -> list[SlotSelection]:
    """Rank variants per slot from the view's named reads; never modify the prescription.

    The view supplies the selector configuration, dated facts and history, so a live adapter
    build and a document build run the same code and cannot drift on where a fact came from.
    """
    on_date = store.for_date
    cfg = (
        config
        if config is not None
        else SelectionConfig.from_document(store.config.selection)
    )
    comparison = (
        comparability
        if comparability is not None
        else ComparisonConfig.from_document(store.config.selection_comparability)
    )
    template = templates.SessionTemplate.from_document(
        session_type, store.config.session_types,
    )
    extra = _catalogue(store.config.variants).get(session_type, {})
    slot_ids = {
        slot.id: tuple(dict.fromkeys((*slot.exercises, *extra.get(slot.id, ()))))
        for slot in template.slots
    }
    entities = (
        store.taxonomy.entities
        if store.taxonomy is not None
        else exercises.taxonomy().entities
    )
    if context is None:
        wanted = tuple(sorted({item for ids in slot_ids.values() for item in ids}))
        context = _light_context(store, wanted, entities)
    else:
        # Never trust the caller's loaded range: a context built to a later end (or from a
        # whole-history frame) would otherwise let a future set, symptom or profile change a
        # past selection. The slice is inclusive, so a session on the date still counts.
        context = context.as_of_store(store, on_date)
    injury = store.injury_signal(ramp_week=context.block_week_index)
    stress_cfg = recent_stress.StressConfig.from_document(store.config.stress)
    stress = recent_stress.compute(
        context.sets, on_date, config=stress_cfg, entities=entities,
    )
    # Ratings are dated observations: a rating recorded after on_date must not vote.
    suitability = store.exercise_suitability(as_of=on_date)
    taxes = selection_tax.TaxConfig.from_document(store.config.selection_tax)
    all_ids = sorted({item for ids in slot_ids.values() for item in ids})
    veto_report = store.constraints(all_ids)
    vetoed = {exercise_id for exercise_id, _ in veto_report.vetoes}
    active_regions = {
        region.region: set(region.linked_exercises)
        for region in injury.regions if region.status == injury_signal.STATUS_ACTIVE
    }

    out: list[SlotSelection] = []
    for slot in template.slots:
        candidate_ids = list(slot_ids.get(slot.id, slot.exercises))
        if len(candidate_ids) < 2:
            continue
        current, ranked, linked = _rank_candidates(
            context, slot, candidate_ids, comparison=comparison,
            include_different=include_different, vetoed=vetoed, suitability=suitability,
            stress=stress, stress_cfg=stress_cfg, cfg=cfg, taxes=taxes,
            active_regions=active_regions, entities=entities,
        )
        if not ranked:
            continue
        current_tax = taxes.for_exercise(current)
        (
            suggested, source, reason, tax_reason, candidate_tax, trigger, symptom_trigger,
        ) = _protective_suggestion(
            slot, ranked, current, current_tax=current_tax, linked=linked,
            active_regions=active_regions, symptom_flare=bool(context.symptom_flare),
        )
        # Stable preference: a tie keeps the current variant.
        if suggested != current:
            top = next(c for c in ranked if c.exercise_id == suggested)
            current_c = next(
                (c for c in ranked if c.exercise_id == current), None
            )
            if current_c is not None and abs(top.score - current_c.score) < 1e-9:
                suggested = current
                reason = "tie; keep the current variant"
        out.append(SlotSelection(
            slot_id=slot.id,
            current=current,
            suggested=suggested,
            changed=suggested != current,
            source=source,
            reason=reason,
            candidates=ranked,
            comparison_class=(
                next(c.comparison_class for c in ranked if c.exercise_id == suggested)
                if suggested != current else "A"
            ),
            requires_confirmation=(
                suggested != current and next(
                    c.comparison_class for c in ranked if c.exercise_id == suggested
                ) != "A"
            ),
            trigger=trigger,
            safety_blocked=symptom_trigger,
            tax_reason=tax_reason,
            current_tax=current_tax.as_dict() if current_tax else None,
            candidate_tax=candidate_tax,
        ))
    return out


def as_dict(report: list[SlotSelection]) -> list[dict[str, Any]]:
    return [row.as_dict() for row in report]

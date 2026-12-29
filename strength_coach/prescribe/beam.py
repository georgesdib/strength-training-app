"""Seeded bounded beam over complete exercise assignments.

Step 4B is the search layer only. Candidate pools are supplied by the caller in seeded
dwell order (issue #113 stage 3); this module keeps partial assignments by candidate-rank
cost, then runs the real read-only evaluator only on the final beam. Exact ties break by
the seeded assignment key, then canonical ids — never by pool/list order beyond the
seeded ranks themselves. The final build remains Step 4C.

This is not a globally optimal search and does not score partial prescriptions. When structural
metadata is supplied, partial expansion tracks required-pattern coverage and prunes only branches
that can no longer satisfy the policy; beam-width pruning then applies to the structurally viable
set. Only final complete assignments receive the real pipeline score.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from strength_coach.features import dwell as dwell_feature
from strength_coach.prescribe.evaluator import (
    AssignmentEvaluation,
    EvaluationInputs,
    candidate_ids,
    evaluate_assignment,
)
from strength_coach.prescribe.generator import patterns_assignable
from strength_coach.prescribe.seed import PINNED_SEED

DEFAULT_BEAM_WIDTH = 4
DEFAULT_CANDIDATE_CAP = 6
DEFAULT_FULL_EVALUATION_BUDGET = DEFAULT_BEAM_WIDTH


class BeamError(ValueError):
    """The beam cannot form a complete assignment from the supplied pools."""

    code = "assignment_search"


class BeamEligibilityError(BeamError):
    """A field-level pool failure; no blueprint fallback is allowed."""

    def __init__(self, slot_id: str, message: str) -> None:
        self.slot_id = slot_id
        super().__init__(f"{slot_id}: {message}")


@dataclass(frozen=True)
class BeamConfig:
    """Search width and evaluation limits for candidate-session resolution."""

    width: int = DEFAULT_BEAM_WIDTH
    max_candidates_per_slot: int = DEFAULT_CANDIDATE_CAP
    max_full_evaluations: int = DEFAULT_FULL_EVALUATION_BUDGET

    def __post_init__(self) -> None:
        if self.width < 1:
            raise ValueError("beam width must be positive")
        if self.max_candidates_per_slot < 1:
            raise ValueError("max_candidates_per_slot must be positive")
        if self.max_full_evaluations < 1:
            raise ValueError("max_full_evaluations must be positive")


@dataclass(frozen=True)
class BeamResult:
    """Search outcome.

    best is None when no evaluated assignment is feasible; diagnostic then preserves the best
    scored result for the caller, but it is never a successful generated session. truncated
    means a candidate cap or the full-evaluation budget removed options; partial beam pruning is
    counted separately by pruned, and structural dead ends by structural_pruned. Candidate cap
    selection retains candidates needed for required-pattern coverage before other truncation.
    """

    best: AssignmentEvaluation | None
    diagnostic: AssignmentEvaluation | None
    evaluated: tuple[AssignmentEvaluation, ...]
    pruned: int
    truncated: bool
    candidate_cap_applied: bool
    evaluation_budget_applied: bool
    candidate_ids_removed: int
    structural_pruned: int
    final_assignments_pruned: int
    exhaustive: bool
    reason: str
    #: Number of search attempts made by an escalation loop (1 = no retry).
    search_attempts: int = 1
    #: Beam limits of the attempt that produced this result.
    beam_config_used: BeamConfig | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "best": self.best.as_dict() if self.best is not None else None,
            "diagnostic": (
                self.diagnostic.as_dict() if self.diagnostic is not None else None
            ),
            "evaluated": len(self.evaluated),
            "pruned": self.pruned,
            "candidate_ids_removed": self.candidate_ids_removed,
            "structural_pruned": self.structural_pruned,
            "final_assignments_pruned": self.final_assignments_pruned,
            "candidate_cap_applied": self.candidate_cap_applied,
            "evaluation_budget_applied": self.evaluation_budget_applied,
            "truncated": self.truncated,
            "exhaustive": self.exhaustive,
            "reason": self.reason,
            "search_attempts": self.search_attempts,
            "beam_config_used": (
                {
                    "width": self.beam_config_used.width,
                    "max_candidates_per_slot": self.beam_config_used.max_candidates_per_slot,
                    "max_full_evaluations": self.beam_config_used.max_full_evaluations,
                }
                if self.beam_config_used is not None
                else None
            ),
        }


@dataclass(frozen=True)
class BeamStructure:
    """Required-pattern metadata used for partial-assignment feasibility.

    patterns_by_slot maps each slot to candidate -> materialised pattern key. It is supplied by
    the generator so the beam shares the same structural vocabulary as candidate-pool feasibility.
    """

    required_patterns: tuple[str, ...]
    patterns_by_slot: Mapping[str, Mapping[str, str | None]]
    #: Exercises with known history; choose-one options prefer them at
    #: equal rank (structural feasibility guard, as in pool ordering).
    known_history: frozenset[str] = frozenset()


@dataclass(frozen=True)
class _Partial:
    assignment: tuple[tuple[str, str], ...]
    order_cost: int
    ranks: tuple[int, ...]
    covered: frozenset[int] = frozenset()


def _slot_candidates(
    slot,
    candidates: Mapping[str, Sequence[str]],
    cap: int,
    structure: BeamStructure | None,
) -> tuple[tuple[str, ...], int, bool]:
    """
    Return one slot's capped, de-duplicated candidate tuple.

    The count reports ids removed by the cap and the flag reports whether the cap applied.
    Candidates that cover a required pattern are kept ahead of the cap, so structural coverage
    cannot be lost to truncation.
    """
    raw = candidates.get(slot.id)
    if raw is None:
        raise BeamEligibilityError(slot.id, "eligible candidate pool is missing")
    try:
        unique = candidate_ids(raw, where=f"slot {slot.id!r}")
    except ValueError as exc:
        raise BeamEligibilityError(slot.id, str(exc)) from exc

    selected_indices = set(range(min(cap, len(unique))))
    if structure is not None:
        patterns = structure.patterns_by_slot.get(slot.id, {})
        for pattern in structure.required_patterns:
            if any(patterns.get(unique[index]) == pattern for index in selected_indices):
                continue
            # Reserve the canonical-smallest covering candidate: the reserve
            # is a structural guarantee, not a preference, so it must not
            # depend on where the seeded draw placed the covering lifts.
            covering = [
                index
                for index, exercise_id in enumerate(unique)
                if patterns.get(exercise_id) == pattern
            ]
            if covering:
                selected_indices.add(min(covering, key=lambda index: unique[index]))
    selected = [unique[index] for index in sorted(selected_indices)]
    return (
        tuple(selected),
        max(0, len(unique) - len(selected)),
        len(unique) > cap,
    )


def _prepare_slot_specs(
    base_template,
    candidates: Mapping[str, Sequence[str]],
    config: BeamConfig,
    structure: BeamStructure | None,
    seed: int = PINNED_SEED,
) -> tuple[list, dict[str, set[str]], dict[str, dict[str, str | None]], int, bool, tuple]:
    """Truncate each slot's pool and precompute the patterns the beam may still assign.

    The slot cap is applied before the search so width and evaluation budgets stay meaningful;
    a truncation that makes the required patterns unreachable fails here, before any build.
    Returns the slot specs, the capped patterns and lookup, the removed-candidate count, the
    cap flag, and the required pattern tuple.
    """
    known = {slot.id for slot in base_template.slots}
    if not known:
        raise BeamError("template has no slots")
    unknown = set(candidates) - known
    if unknown:
        raise ValueError(f"unknown slot(s) in candidates: {sorted(unknown)}")

    required = structure.required_patterns if structure is not None else ()
    slot_specs = []
    candidate_ids_removed = 0
    candidate_cap_applied = False
    grouped = {}
    for group, alternatives in getattr(base_template, "choose_one", ()):
        for alt in alternatives:
            grouped[alt] = (group, alternatives)
    emitted_groups: set[str] = set()
    for slot in base_template.slots:
        if slot.id in grouped:
            group, alternatives = grouped[slot.id]
            if group in emitted_groups:
                continue
            emitted_groups.add(group)
            # One spec per group: candidates encoded "slot_id:exercise_id",
            # ordered by within-alternative rank, known history, then the
            # seeded draw keyed by (seed, group id, exercise id), then
            # canonical ids; capped per alternative so every alternative
            # stays reachable.
            per_alt = []
            for alt_id in alternatives:
                alt_slot = next(s for s in base_template.slots if s.id == alt_id)
                if not candidates.get(alt_id):
                    per_alt.append((alt_id, ()))
                    continue
                alt_candidates, removed, capped = _slot_candidates(
                    alt_slot, candidates, config.max_candidates_per_slot, structure
                )
                candidate_ids_removed += removed
                candidate_cap_applied = candidate_cap_applied or capped
                per_alt.append((alt_id, alt_candidates))
            ranked_options = [
                (rank, alt_id, exercise_id)
                for alt_id, alt_candidates in per_alt
                for rank, exercise_id in enumerate(alt_candidates)
            ]
            known = structure.known_history if structure is not None else frozenset()
            ranked_options.sort(
                key=lambda item: (
                    item[0],
                    0 if item[2] in known else 1,
                    -dwell_feature.candidate_unit(
                        seed=seed, unit_id=group, exercise_id=item[2]
                    ),
                    item[1],
                    item[2],
                )
            )
            encoded = [
                f"{alt_id}:{exercise_id}"
                for _rank, alt_id, exercise_id in ranked_options
            ]
            slot_specs.append((slot, tuple(encoded)))
            continue
        slot_candidates, removed, capped = _slot_candidates(
            slot, candidates, config.max_candidates_per_slot, structure
        )
        slot_specs.append((slot, slot_candidates))
        candidate_ids_removed += removed
        candidate_cap_applied = candidate_cap_applied or capped

    capped_patterns: dict[str, set[str]] = {}
    capped_lookup: dict[str, dict[str, str | None]] = {}
    if structure is not None:
        for slot, slot_candidates in slot_specs:
            capped_lookup[slot.id] = {}
            for exercise_id in slot_candidates:
                if ":" in exercise_id:
                    alt_id, bare = exercise_id.split(":", 1)
                    capped_lookup[slot.id][exercise_id] = (
                        structure.patterns_by_slot.get(alt_id, {}).get(bare)
                    )
                else:
                    capped_lookup[slot.id][exercise_id] = (
                        structure.patterns_by_slot.get(slot.id, {}).get(exercise_id)
                    )
            capped_patterns[slot.id] = {
                pattern
                for pattern in capped_lookup[slot.id].values()
                if pattern is not None
            }
        if not patterns_assignable(required, capped_patterns):
            raise BeamError(
                "candidate pools cannot satisfy required patterns after truncation"
            )
    return (
        slot_specs, capped_patterns, capped_lookup, candidate_ids_removed,
        candidate_cap_applied, required,
    )


def _run_beam(
    base_template,
    slot_specs: list,
    config: BeamConfig,
    structure: BeamStructure | None,
    capped_patterns: dict[str, set[str]],
    capped_lookup: dict[str, dict[str, str | None]],
    required: tuple,
    seed: int = PINNED_SEED,
) -> tuple[list[_Partial], int, int]:
    """Expand and prune complete-assignment beam levels, one template slot at a time.

    The cheap order cost is the sum of each candidate's position in its seeded
    dwell-ordered option list (the merged option list for a choose-one group). A
    structural filter removes partial assignments whose remaining slots cannot cover the
    required patterns; the width
    truncation happens after that filter so it never discards the only viable branch.
    """
    beam: list[_Partial] = [_Partial((), 0, (), frozenset())]
    pruned = 0
    structural_pruned = 0
    for position, (slot, slot_candidates) in enumerate(slot_specs):
        expanded: list[_Partial] = []
        for partial in beam:
            for rank, exercise_id in enumerate(slot_candidates):
                covered = partial.covered
                if structure is not None:
                    pattern = capped_lookup[slot.id].get(exercise_id)
                    if pattern is not None:
                        for required_index, required_pattern in enumerate(required):
                            if (
                                required_index not in covered
                                and required_pattern == pattern
                            ):
                                covered = covered | {required_index}
                                break
                if ":" in exercise_id:
                    alt_id, bare = exercise_id.split(":", 1)
                    pair = (alt_id, bare)
                else:
                    pair = (slot.id, exercise_id)
                expanded.append(
                    _Partial(
                        partial.assignment + (pair,),
                        partial.order_cost + rank,
                        partial.ranks + (rank,),
                        covered,
                    )
                )
        if structure is not None:
            future_patterns = {
                future.id: capped_patterns[future.id]
                for future, _c in slot_specs[position + 1:]
            }
            viable: list[_Partial] = []
            for item in expanded:
                outstanding = [
                    required[index]
                    for index in range(len(required))
                    if index not in item.covered
                ]
                if patterns_assignable(outstanding, future_patterns):
                    viable.append(item)
                else:
                    structural_pruned += 1
            expanded = viable
        # Order cost (rank sum), then the seeded assignment key, then
        # canonical assignment: template slot order never decides a tie.
        expanded.sort(
            key=lambda item: (
                item.order_cost,
                dwell_feature.assignment_tie_key(
                    seed=seed, assignment=item.assignment
                ),
                tuple(sorted(item.assignment)),
            )
        )
        pruned += max(0, len(expanded) - config.width)
        beam = expanded[: config.width]
        if not beam:
            raise BeamError(
                "no partial assignment can satisfy the remaining required patterns"
            )

    if structure is not None:
        before = len(beam)
        beam = [item for item in beam if len(item.covered) == len(required)]
        structural_pruned += before - len(beam)
        if not beam:
            raise BeamError("no complete assignment satisfies the required patterns")
    return beam, pruned, structural_pruned


def _evaluate_finalists(
    store,
    *,
    for_date: str,
    base_template,
    candidates: Mapping[str, Sequence[str]],
    inputs: EvaluationInputs | None,
    evaluator: Callable[..., AssignmentEvaluation],
    working: Mapping[str, Any],
    final: Sequence[_Partial],
) -> tuple[list[AssignmentEvaluation], dict[tuple, tuple[int, ...]]]:
    """Run the full evaluator on each surviving complete assignment exactly once.

    Only the finalists reach the real prescription pipeline; every evaluation shares the
    caller's precomputed inputs, so the search cost stays bounded.
    """
    ranks_by_assignment = {partial.assignment: partial.ranks for partial in final}
    evaluated: list[AssignmentEvaluation] = []
    for partial in final:
        evaluated.append(
            evaluator(
                store,
                for_date=for_date,
                base_template=base_template,
                assignment=dict(partial.assignment),
                candidate_pools=candidates,
                inputs=inputs,
                **working,
            )
        )
    return evaluated, ranks_by_assignment


def search(
    store,
    *,
    for_date: str,
    base_template,
    candidates: Mapping[str, Sequence[str]],
    config: BeamConfig | None = None,
    structure: BeamStructure | None = None,
    inputs: EvaluationInputs | None = None,
    evaluator: Callable[..., AssignmentEvaluation] = evaluate_assignment,
    evaluator_kwargs: Mapping[str, Any] | None = None,
    seed: int = PINNED_SEED,
) -> BeamResult:
    """Search complete assignments and evaluate the final beam only.

    The cheap partial order is the sum of each candidate's position in its seeded
    dwell-ordered option list (the merged option list for a choose-one group). The
    full evaluator sees only complete assignments and
    makes the final choice by the lexicographic quality hierarchy, rank cost,
    then the seeded assignment tie-break (canonical ids only after an exact
    hash tie). No wall-clock, global RNG, or blueprint fallback is used;
    direct callers pin ``seed`` by default.
    """
    cfg = config or BeamConfig()
    working = evaluator_kwargs or {}
    (
        slot_specs, capped_patterns, capped_lookup, candidate_ids_removed,
        candidate_cap_applied, _required,
    ) = _prepare_slot_specs(base_template, candidates, cfg, structure, seed=seed)
    beam, pruned, structural_pruned = _run_beam(
        base_template, slot_specs, cfg, structure, capped_patterns, capped_lookup,
        _required, seed=seed,
    )
    final_assignments_pruned = max(0, len(beam) - cfg.max_full_evaluations)
    evaluation_budget_applied = final_assignments_pruned > 0
    final = beam[: cfg.max_full_evaluations]
    evaluated, ranks_by_assignment = _evaluate_finalists(
        store,
        for_date=for_date,
        base_template=base_template,
        candidates=candidates,
        inputs=inputs,
        evaluator=evaluator,
        working=working,
        final=final,
    )
    if not evaluated:
        raise BeamError("beam produced no complete assignment to evaluate")

    def result_key(result: AssignmentEvaluation) -> tuple:
        # WP6: compare the lexicographic role-quality hierarchy, not the old
        # composite score. Rank cost follows; the final tie-break is the
        # seeded assignment key (issue #113 stage 3), canonical assignment
        # only after an exact hash tie.
        seeded_tie = dwell_feature.assignment_tie_key(
            seed=seed, assignment=result.assignment
        )
        # Rank cost is the sum of each chosen option's position in its
        # seeded option list (merged option order for a choose-one group),
        # not the per-slot rank tuple: a tuple would let template slot
        # order decide exact ties before the seeded key.
        rank_cost = sum(ranks_by_assignment.get(tuple(result.assignment), (99,)))
        canonical = tuple(sorted(result.assignment))
        quality = getattr(result, "quality_key", None)
        if quality is None:
            # Test doubles and older callers may not carry the snapshot.
            return (result.score, rank_cost, seeded_tie, canonical)
        return (*quality[:-1], rank_cost, seeded_tie, canonical)

    feasible = [result for result in evaluated if result.feasible]
    best = min(feasible, key=result_key) if feasible else None
    diagnostic = min(evaluated, key=result_key)
    exhaustive = (
        pruned == 0
        and candidate_ids_removed == 0
        and final_assignments_pruned == 0
    )
    truncated = candidate_ids_removed > 0 or final_assignments_pruned > 0

    if best is None:
        if exhaustive:
            reason = (
                f"exhaustive search found no feasible assignment among "
                f"{len(evaluated)} evaluated"
            )
        else:
            reason = (
                f"no feasible assignment found among {len(evaluated)} evaluated; "
                f"search was not exhaustive (best diagnostic score "
                f"{diagnostic.score:.4f})"
            )
    else:
        reason = f"selected a feasible assignment from {len(evaluated)} evaluated"
    if pruned:
        reason += f"; {pruned} partial assignment(s) pruned by beam width"
    if structural_pruned:
        reason += f"; {structural_pruned} partial assignment(s) pruned as structurally impossible"
    if candidate_ids_removed:
        reason += f"; {candidate_ids_removed} candidate(s) removed by slot cap"
    if final_assignments_pruned:
        reason += (
            f"; {final_assignments_pruned} final assignment(s) removed by "
            f"evaluation budget {cfg.max_full_evaluations}"
        )
    structural_reasons = getattr(diagnostic, "structural_violations", ())
    if best is None and structural_reasons:
        reason += "; structural: " + "; ".join(structural_reasons)

    return BeamResult(
        best=best,
        diagnostic=diagnostic,
        evaluated=tuple(evaluated),
        pruned=pruned,
        truncated=truncated,
        candidate_cap_applied=candidate_cap_applied,
        evaluation_budget_applied=evaluation_budget_applied,
        candidate_ids_removed=candidate_ids_removed,
        structural_pruned=structural_pruned,
        final_assignments_pruned=final_assignments_pruned,
        exhaustive=exhaustive,
        reason=reason,
        beam_config_used=cfg,
    )

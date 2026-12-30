"""Apply a deload decision to prescription items.

The decision itself lives in `features.deload` (flag-off) or is derived
by the Rust core from raw facts (flag-on, schema v23). This layer owns
the item arithmetic and the adapter warning/note composition both
paths share: the core returns structured facts, never copy. The
reducer is one-way: it never raises a set count, never removes an
exercise and never pushes a primary-compound RIR outside the
configured cap.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import replace

from strength_coach.features.deload import DeloadConfig, DeloadDecision
from strength_coach.prescribe import loads, warmup
from strength_coach.prescribe.models import Prescription, PrescriptionItem


def suggest(
    prescription: Prescription,
    decision: DeloadDecision | None,
    *,
    reason: str | None = None,
) -> Prescription:
    """Record a scheduled deload as a suggestion, without changing the session.

    `reason` lets the caller add the context only it has (for example a local reactive
    deload already in force on part of the session). The policy copy is composed in
    `features.deload.suggestion_copy`; this layer never invents wording.
    """
    if decision is None:
        return prescription
    text = reason or decision.reason
    return replace(
        prescription,
        warnings=prescription.warnings + (suggestion_warning(text),),
        notes={
            **prescription.notes,
            "deload_suggestion": {
                "trigger": decision.trigger,
                "reason": text,
                "block_week": decision.block_week,
                "applied": False,
            },
        },
    )



def deload_warning(decision: DeloadDecision, cfg: DeloadConfig) -> str:
    """The MOD-DELOAD-001 warning copy for one applied decision.

    One composer for the flag-off reducer and the flag-on
    conversion (which builds the decision from the core's
    structured outcome), so the safety story cannot drift
    between paths.
    """
    label = "reactive deload: " if "reactive" in decision.trigger else ""
    if decision.scope == "local":
        # The warning is the whole safety story for an automatic scoped change: which region,
        # which evidence, what it did, and the one action that clears it.
        if decision.scope_source == "attributed":
            scope_label = f"{len(decision.exercise_ids)} attributed exercise(s)"
            unchanged = "items outside the scope unchanged"
        elif decision.scope_source == "mixed":
            scope_label = f"{len(decision.exercise_ids)} exercises"
            unchanged = "attribution used where recorded; items outside the scope unchanged"
        else:
            scope_label = f"{len(decision.exercise_ids)} mapped exercises"
            unchanged = "unrelated patterns unchanged"
        return (
            f"MOD-DELOAD-001: {decision.reason}; "
            f"in scope: {scope_label} "
            f"({', '.join(decision.regions)}); "
            f"sets -{cfg.set_reduction} (floor {cfg.minimum_sets}), "
            f"load factor {cfg.load_multiplier:.0%} (most restrictive), "
            f"RIR +{cfg.rir_add}; {unchanged}. "
            f"Clears with a level 0 reading."
        )
    elif decision.scope == "spinal_cost":
        return (
            f"MOD-DELOAD-001: {label}{decision.reason}; "
            f"sets -{cfg.set_reduction} (floor {cfg.minimum_sets}), "
            f"load factor {cfg.load_multiplier:.0%} (most restrictive), "
            f"RIR +{cfg.rir_add}; in scope: {len(decision.exercise_ids)} high-fatigue "
            f"spinal exercise(s); unrelated work unchanged. Clears when the weekly spinal "
            f"cost returns under the cap."
        )
    else:
        return (
            f"MOD-DELOAD-001: {label}{decision.reason}; "
            f"sets -{cfg.set_reduction} (floor {cfg.minimum_sets}), "
            f"load factor {cfg.load_multiplier:.0%} (most restrictive), "
            f"RIR +{cfg.rir_add}"
        )


def deload_note(
    decision: DeloadDecision,
    cfg: DeloadConfig,
    *,
    items_changed_sets: int,
    items_changed_loads: int,
    rir_capped: int,
) -> dict:
    """The documented `deload` note shape for one applied decision."""
    return {
        "trigger": decision.trigger,
        "reason": decision.reason,
        "block_week": decision.block_week,
        "scope": decision.scope,
        "scope_source": decision.scope_source,
        "attribution": list(decision.attribution),
        "regions": list(decision.regions),
        "patterns": list(decision.patterns),
        "evidence": list(decision.evidence),
        "policy": decision.policy,
        "set_reduction": cfg.set_reduction,
        "minimum_sets": cfg.minimum_sets,
        "load_multiplier": cfg.load_multiplier,
        "rir_add": cfg.rir_add,
        "items_changed_sets": items_changed_sets,
        "items_changed_loads": items_changed_loads,
        "rir_capped": rir_capped,
    }


def suggestion_warning(text: str) -> str:
    """The suggestion warning copy for composed suggestion text."""
    return f"deload suggested: {text}; train as planned unless confirmed"


def apply_items(
    items: Iterable[PrescriptionItem],
    decision: DeloadDecision | None,
    *,
    config: DeloadConfig | None = None,
    prior_load_factors: Mapping[str, float] | None = None,
    primary_compounds: Iterable[str] = (),
) -> tuple[tuple[PrescriptionItem, ...], str | None, dict | None, str]:
    """Reduce one deload week without ever adding work.

    `prior_load_factors` is the cumulative factor already applied by earlier modifiers,
    including readiness, continuity and the technique throttle. The deload uses the more
    restrictive single factor: if an earlier modifier is already stricter than the deload
    multiplier, the deload does not cut load again.
    """
    if decision is None:
        return tuple(items), None, None, "full"
    cfg = config if config is not None else DeloadConfig.load()
    factors = dict(prior_load_factors or {})
    primary = {str(value) for value in primary_compounds}
    refs = ("MOD-DELOAD-001",)
    out: list[PrescriptionItem] = []
    changed_sets = 0
    changed_loads = 0
    capped_rir = 0
    for item in items:
        # Scope first: a local decision leaves every item it does not name byte-identical.
        if not decision.applies_to(item.exercise_id):
            out.append(item)
            continue
        if item.essential and not cfg.include_essential:
            out.append(item)
            continue
        # One-way floor: a 1-set item stays at 1 even when the configured floor is 2.
        proposed = item.sets - cfg.set_reduction
        new_sets = min(item.sets, max(cfg.minimum_sets, proposed))
        if new_sets != item.sets:
            changed_sets += 1
        new_load = item.load_kg
        applied_ratio = 1.0
        prior = max(1e-9, float(factors.get(item.exercise_id, 1.0)))
        if new_load is not None and cfg.load_multiplier < prior:
            # Apply only the difference needed to reach the deload factor from the base load;
            # never multiply an already-reduced load by another independent factor.
            ratio = cfg.load_multiplier / prior
            candidate = loads.round_down(new_load * ratio, item.rounding_increment_kg)
            if candidate != new_load:
                changed_loads += 1
                new_load = candidate
                applied_ratio = ratio
        groups = item.set_groups
        if groups and applied_ratio < 1.0:
            # The groups are the execution targets, so the planned reduction scales every
            # group by the same ratio and leaves the per-item arithmetic intact. A deload
            # withholds the structure (the planner refuses one on a deload week), so this
            # keeps the invariant honest if that ever changes (DEC-RESOLVER-18).
            groups = tuple(
                replace(
                    group,
                    load_kg=loads.round_down(
                        group.load_kg * applied_ratio, item.rounding_increment_kg
                    ),
                )
                if group.load_kg not in (None, 0.0) else group
                for group in groups
            )
        new_rir = (
            item.rir_target
            if item.effort_model == "quality" or item.rir_target is None
            else item.rir_target + cfg.rir_add
        )
        if item.exercise_id in primary and new_rir is not None:
            capped = min(cfg.primary_rir_cap, new_rir)
            if capped != new_rir:
                capped_rir += 1
            new_rir = capped
        out.append(replace(
            item,
            sets=new_sets,
            load_kg=new_load,
            rir_target=new_rir,
            set_groups=groups,
            rationale_refs=item.rationale_refs + refs,
            load_factor=item.load_factor * applied_ratio,
        ))
    warning = deload_warning(decision, cfg)
    note = deload_note(
        decision, cfg,
        items_changed_sets=changed_sets,
        items_changed_loads=changed_loads,
        rir_capped=capped_rir,
    )
    return tuple(out), warning, note, "fatigue_reduced"


def apply(
    prescription: Prescription,
    decision: DeloadDecision | None,
    *,
    config: DeloadConfig | None = None,
    prior_load_factors: Mapping[str, float] | None = None,
    primary_compounds: Iterable[str] = (),
) -> Prescription:
    """Compatibility wrapper for callers that hold a full Prescription."""
    items, warning, note, fallback = apply_items(
        prescription.items, decision, config=config,
        prior_load_factors=prior_load_factors,
        primary_compounds=primary_compounds,
    )
    if decision is None or note is None:
        return prescription
    return replace(
        prescription,
        items=warmup.refresh(items),
        fallback_level=fallback,
        warnings=prescription.warnings + (warning,),
        notes={**prescription.notes, "deload": note},
    )

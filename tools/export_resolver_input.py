"""Export one Rust-resolver input document (issue #80, P0) as JSON.

The Rust experiment consumes a single resolved document: session, slots with
their finite candidate pools and per-candidate facts, constraints and
settings. This script is the adapter that resolves those facts from the real
database and config, reusing the production gather/template/catalogue code
paths so the document cannot quietly disagree with what the Python resolver
would see:

* template, policy, candidate catalogue, pattern registry, slot roles,
  permitted patterns and raw pools come from `prescribe.generator` (the same
  private helpers `candidate_pools` uses; a tool reusing them is preferable to
  a second copy of the pool rules drifting apart);
* suitability, dwell counters, last-used dates, constraint vetoes, the injury
  signal and previous slot choices come through `StoreView`;
* spinal cap/spent come from the feature settings and the authoritative
  weekly spinal rule; volume target/done/band from the weekly panel;
* the e1RM basis per candidate is the production load-base selector
  (`features.e1rm_source.select_load_base`) over the rule context, with the
  engine's continuity-aware decay restated (gap >= 28 days: no decay, the
  continuity modifier owns that absence instead).

Pools are the *raw* pools (template + catalogue, catalogue order), including
candidates the Python eligibility layer would exclude: the facts that exclude
them travel with each candidate so the Rust core owns eligibility and can
report every exclusion in its diagnostics. Suggestion-only filtering is
adapter work and is not applied here; unrated candidates are exported with
`suitability: null` and the eligibility settings say what that means.

The database is opened read-only (`mode=ro`, `PRAGMA query_only=ON`) and
nothing is written. The output contains real history-derived facts when run
against the real database: write it to a local file, never commit it.
Committed fixtures under `rust/fixtures/` are synthetic.

Known stubs (also in rust/README.md):

* `equipment` is always null: the taxonomy carries no equipment field.
* `settings.node_budget` has no Python counterpart (the beam has width/cap/
  evaluation budgets instead); it defaults to a P0 placeholder and can be
  overridden with `--node-budget`.
* `spinal_cost` is the base cost of one exposure. The Python weekly rule
  scales cost by exposure sets; `constraints.spinal.spent` is that rule's
  authoritative output, and how the Rust search charges a proposed session
  against the cap is a P1 modelling decision.
* Readiness, deload, minimum-session shaping and top-set blockers are not
  exported in P0: the document describes a normal template session.

    python tools/export_resolver_input.py --db /path/to/coach.db \
        --date 2027-01-04 --session-type squat --out /tmp/resolver-input.json
    python tools/export_resolver_input.py --db ... --date ... \
        --session-type hinge --seed 42   # optional: pin the dwell draw
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from strength_coach.domain.athlete_state import suitability_values  # noqa: E402
from strength_coach.features import demands as demands_feature  # noqa: E402
from strength_coach.features import e1rm_decay, e1rm_source, injury_signal, volume  # noqa: E402
from strength_coach.prescribe import generator, selection_tax, templates, volume_budget  # noqa: E402
from strength_coach.prescribe.config import Thresholds  # noqa: E402
from strength_coach.prescribe.gather import derived_inputs  # noqa: E402
from strength_coach.prescribe.inputs import override_in_force  # noqa: E402
from strength_coach.prescribe.store_view import StoreView  # noqa: E402
from strength_coach.rules import RuleContext  # noqa: E402
from strength_coach.utils import exercises  # noqa: E402

SCHEMA_VERSION = 1
# P0 placeholder: no Python setting maps to a search node budget yet.
DEFAULT_NODE_BUDGET = 200_000


def _candidate(
    exercise_id: str,
    *,
    view: StoreView,
    registry: Any,
    tax_config: selection_tax.TaxConfig,
    demand_catalogue: demands_feature.DemandCatalogue,
    thresholds: Thresholds,
    suitability: Mapping[str, Mapping[str, Any]],
    vetoes: Mapping[str, str],
    injury_excluded: Any,
    dwell_counts: Mapping[str, int],
    last_used: Mapping[str, str],
    e1rm_basis: Mapping[str, Any] | None,
) -> dict[str, Any]:
    taxonomy = view.taxonomy.entities if view.taxonomy is not None else {}
    entity = taxonomy.get(exercise_id, {})
    pattern = entity.get("pattern")
    pattern = str(pattern) if pattern else None
    rating = suitability.get(exercise_id)
    tax = tax_config.for_exercise(exercise_id)
    spinal_cost = view.features.spinal_costs.get(
        exercise_id, entity.get("spinal_cost")
    )
    return {
        "exercise_id": exercise_id,
        "pattern": pattern,
        "family": registry.family_of(pattern) if pattern else None,
        "volume_group": volume.volume_target_key(pattern) if pattern else None,
        "primary_muscles": [str(m) for m in entity.get("primary_muscles") or []],
        "main_lift": bool(entity.get("main_lift")),
        "primary_compound": bool(entity.get("primary_compound")),
        "loadable": bool(entity.get("loadable")),
        "time_based": bool(entity.get("time_based")),
        "spinal_cost": float(spinal_cost) if spinal_cost is not None else None,
        "selection_tax": tax.as_dict() if tax is not None else None,
        "demands": {
            dimension: claim["level"]
            for dimension, claim in demand_catalogue.profile(exercise_id).items()
        },
        "dwell_count": int(dwell_counts.get(exercise_id, 0)),
        "last_choice_date": last_used.get(exercise_id),
        "suitability": suitability_values(rating) if rating is not None else None,
        "vetoed": exercise_id in vetoes,
        "veto_reason": vetoes.get(exercise_id),
        "injury_excluded": generator._injury_excludes(
            exercise_id, injury_excluded, taxonomy
        ),
        "pattern_disabled": not registry.exercise_enabled(exercise_id, taxonomy),
        "e1rm_basis": e1rm_basis,
        "load_increment_kg": (
            thresholds.increment_for(exercise_id) if entity.get("loadable") else None
        ),
        # Stub: the taxonomy has no equipment field to resolve this from.
        "equipment": None,
    }


def _e1rm_bases(
    view: StoreView,
    context: RuleContext,
    thresholds: Thresholds,
    exercise_ids: list[str],
    for_date: str,
) -> dict[str, dict[str, Any] | None]:
    """Production load-base selection per candidate; unknown stays null."""
    derived = derived_inputs(view, window_days=thresholds.e1rm_window_days)

    def decay(age_days: float) -> float:
        # Restated from prescribe.engine._e1rm_decay: a gap of 28+ days is
        # owned by the continuity modifier, so the basis does not also decay.
        if context.gap_days is not None and context.gap_days >= 28:
            return 1.0
        return e1rm_decay.factor(age_days, context.decay)

    bases: dict[str, dict[str, Any] | None] = {}
    for exercise_id in exercise_ids:
        estimate = e1rm_source.select_load_base(
            context.sets,
            exercise_id=exercise_id,
            for_date=for_date,
            window_days=thresholds.e1rm_window_days,
            robust_window_days=thresholds.e1rm_robust_window_days,
            source=thresholds.e1rm_source,
            override=override_in_force(
                derived.e1rm_overrides,
                derived.e1rm_withdrawals,
                exercise_id,
                for_date,
            ),
            decay_factor=decay,
            history_equivalents=exercises.history_equivalents(
                exercise_id,
                entities=view.taxonomy.entities if view.taxonomy is not None else None,
            ),
        )
        bases[exercise_id] = (
            None
            if estimate is None
            else {
                "kg": float(estimate.kg),
                "quality": str(estimate.quality),
                "age_days": estimate.age_days,
                "selector": str(estimate.selector),
            }
        )
    return bases


def build_document(
    conn: sqlite3.Connection,
    *,
    for_date: str,
    session_type: str,
    seed: int | None = None,
    node_budget: int = DEFAULT_NODE_BUDGET,
) -> dict[str, Any]:
    """Resolve one input document from an open (read-only) connection."""
    if session_type not in templates.SESSION_TYPES:
        raise ValueError(
            f"unknown session type {session_type!r}; expected one of {templates.SESSION_TYPES}"
        )
    view = StoreView.from_connection(conn, for_date)
    taxonomy = view.taxonomy.entities if view.taxonomy is not None else {}
    template = templates.SessionTemplate.from_document(
        session_type, view.config.session_types
    )
    policy = generator._policy_for_store(view)
    catalogue = generator._candidate_catalogue_for(view, policy)
    registry = generator._registry_for(view, taxonomy)
    main_slot = generator._main_slot(template, taxonomy)
    settings = view.resolver_settings
    thresholds = Thresholds.from_document(view.config.thresholds)
    tax_config = selection_tax.TaxConfig.from_document(view.config.selection_tax)
    demand_catalogue = demands_feature.DemandCatalogue.from_document(view.demands)

    raw_pools = {
        slot.id: generator._candidate_ids(session_type, slot, policy, catalogue)
        for slot in template.slots
    }
    all_candidates = sorted({eid for pool in raw_pools.values() for eid in pool})
    vetoes = dict(view.constraints(all_candidates).vetoes)
    injury = view.injury_signal(
        ramp_week=view.dated_state().block_week_index
    )
    injury_excluded = injury_signal.excluded_exercises(injury)
    suitability = view.exercise_suitability(as_of=for_date)
    dwell_counts = view.dwell_counts()
    last_used = view.last_used(before_date=for_date)
    previous = view.previous_choices(
        session_type=session_type,
        before_date=for_date,
        slot_ids=tuple(slot.id for slot in template.slots),
    )

    context = RuleContext.from_view(
        view,
        end=for_date,
        rep_ranges=templates.all_rep_ranges(body=view.config.session_types),
        spinal_cap=view.features.spinal_cap,
        spinal_costs=view.features.spinal_costs,
        entities=taxonomy,
        decay=e1rm_decay.DecayConfig.from_document(view.config.decay),
    )
    e1rm_bases = _e1rm_bases(view, context, thresholds, all_candidates, for_date)

    slots = []
    for position, slot in enumerate(template.slots):
        role = generator._slot_role(slot, main_slot)
        slots.append(
            {
                "id": slot.id,
                "role": role,
                "essential": bool(slot.essential),
                "scheme": {
                    "sets": int(slot.sets),
                    "reps_low": int(slot.reps_low),
                    "reps_high": int(slot.reps_high),
                    "rir_low": slot.rir_low,
                    "rir_high": slot.rir_high,
                    "rest_seconds": slot.rest_s,
                    "load_source": str(slot.load_source),
                    "power": bool(slot.power),
                    "quality_stop": slot.quality_stop,
                },
                "permitted_patterns": sorted(
                    generator._permitted_patterns(
                        slot, role, policy, main_slot, taxonomy
                    )
                ),
                "previous_exercise_id": previous.get(position),
                "candidates": [
                    _candidate(
                        exercise_id,
                        view=view,
                        registry=registry,
                        tax_config=tax_config,
                        demand_catalogue=demand_catalogue,
                        thresholds=thresholds,
                        suitability=suitability,
                        vetoes=vetoes,
                        injury_excluded=injury_excluded,
                        dwell_counts=dwell_counts,
                        last_used=last_used,
                        e1rm_basis=e1rm_bases.get(exercise_id),
                    )
                    for exercise_id in raw_pools[slot.id]
                ],
            }
        )

    spinal_rule = generator._spinal_rule()
    week_start, _week_end = generator._week_bounds(for_date)
    spinal_spent = generator._weekly_spinal_cost(
        spinal_rule, context.prior_to(for_date), week_start
    )
    panel = volume_budget.week_panel_from_store(
        view, for_date, [], session_type=session_type
    )
    criteria = view.config.role_quality.get("criteria") or {}
    injury_preference_doc = view.config.injury_preference or {}
    injury_enabled = bool(settings.injury_preference_enabled)
    warmup = view.features.warmup

    return {
        "schema_version": SCHEMA_VERSION,
        "session": {"date": for_date, "session_type": session_type},
        "slots": slots,
        "choose_one_groups": [
            {"id": group, "slot_ids": list(alternatives)}
            for group, alternatives in template.choose_one
        ],
        "constraints": {
            "required_patterns": list(
                generator._required_pattern_keys(policy, session_type, registry)
            ),
            "spinal": {
                "cap": float(view.features.spinal_cap),
                "spent": float(spinal_spent),
            },
            "volume": {
                "groups": [
                    {
                        "group": group,
                        "target_sets": float(row["target"]),
                        "done_sets": float(row["completed"]),
                    }
                    for group, row in panel["groups"].items()
                ],
                "band_low_total_sets": float(panel["band"]["low"]),
                "band_high_total_sets": float(panel["band"]["high"]),
                "tolerance": float(view.budget.tolerance),
                "band_min_sets": float(view.budget.band_min),
            },
            "time_target_minutes": int(view.required_target()),
            "top_set": {
                "intent": str(settings.top_set_mode),
                "backoff_percent": float(settings.top_set_backoff_percent),
                "fallback_above_rir": int(settings.top_set_fallback_above_rir),
            },
        },
        "settings": {
            "dwell": {
                "target": int(settings.dwell_target),
                "tau": float(settings.dwell_tau),
                "probability": float(settings.dwell_probability),
                # Optional: reproducibility is not required; a seed only
                # pins the dwell draw when the caller wants it pinned.
                "seed": seed,
            },
            "node_budget": int(node_budget),
            "role_quality_criteria": {
                role: [str(c) for c in criteria.get(role) or []]
                for role in ("main", "secondary", "accessory")
            },
            "eligibility": {
                "require_can_do": bool(settings.require_can_do),
                "unrated_mode": str(settings.unrated_mode),
                "will_do_blocks": bool(settings.will_do_blocks),
                "feels_bad_blocks": bool(settings.feels_bad_blocks),
            },
            "injury_preference": {
                "enabled": injury_enabled,
                "active_regions": list(injury.active_regions),
                "level_values": (
                    {
                        str(k): float(v)
                        for k, v in (injury_preference_doc.get("levels") or {}).items()
                    }
                    if injury_enabled
                    else {}
                ),
                "region_weights": (
                    {
                        str(region): {
                            str(dimension): float(weight)
                            for dimension, weight in (weights or {}).items()
                        }
                        for region, weights in (
                            injury_preference_doc.get("regions") or {}
                        ).items()
                    }
                    if injury_enabled
                    else {}
                ),
            },
            "warmup": {
                "enabled": bool(warmup.enabled),
                "percents": [float(p) for p in warmup.percents],
                "reps": [int(r) for r in warmup.reps],
                "bar_kg": float(warmup.bar_kg),
                "bar_reps": int(warmup.bar_reps),
                "apply_to_essential": bool(warmup.apply_to_essential),
            },
            "time": {
                "set_seconds": float(view.budget.set_seconds),
                "warmup_estimate_minutes": float(view.budget.warmup_estimate_minutes),
            },
        },
    }


def _open_read_only(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True, type=Path, help="SQLite database (read-only)")
    parser.add_argument("--date", required=True, help="session date, YYYY-MM-DD")
    parser.add_argument(
        "--session-type", required=True, choices=templates.SESSION_TYPES
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="optional dwell seed (pins the draw; reproducibility is not required)",
    )
    parser.add_argument("--node-budget", type=int, default=DEFAULT_NODE_BUDGET)
    parser.add_argument("--out", type=Path, default=None, help="write here instead of stdout")
    args = parser.parse_args(argv)

    conn = _open_read_only(args.db)
    try:
        document = build_document(
            conn,
            for_date=args.date,
            session_type=args.session_type,
            seed=args.seed,
            node_budget=args.node_budget,
        )
    finally:
        conn.close()
    text = json.dumps(document, indent=2) + "\n"
    if args.out is not None:
        args.out.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Render the programme summary from configuration.

The strength-programme review and any weekly-volume or spinal-exposure summary must describe
the *current* templates. Hand-written tables drifted once already: the review still named a
single-leg RDL after `DEC-SPINE-05` replaced it with a sumo deadlift. This module renders those
factual tables from `session-types.v1.yaml`, the exercise taxonomy, the volume config and the
spinal rule, so a template change either updates the document or fails its test.

Display grouping is the volume target key (issue #113 stage 2): the weekly
table groups the emitted defaults by the configured `volume_key` of their
pattern, the same grouping the ledger, landmarks and role-quality
comparisons use. Optional accessories are structural `choose_one` groups,
not a lift family; the review names the group structure and counts the
first alternative's sets under its volume key. An unknown exercise or
pattern raises rather than being silently dropped.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from strength_coach.features import volume as volume_feature
from strength_coach.prescribe import templates
from strength_coach.rules import load_document, registry
from strength_coach.utils import config_io, exercises

BEGIN = "<!-- BEGIN GENERATED PROGRAMME SUMMARY -->"
END = "<!-- END GENERATED PROGRAMME SUMMARY -->"

# The documented balanced six-session cycle: two squat, two hinge, two bench emphasis.
CYCLE: tuple[str, ...] = ("squat", "hinge", "bench_squat", "squat", "hinge", "bench_hinge")

class SummaryError(ValueError):
    """The configuration cannot be summarised without guessing."""

    code = "presentation.summary"


@dataclass(frozen=True)
class SessionRow:
    """Normalized session record used when producing prescription summaries."""

    session_type: str
    work: list[str]
    sets: int
    spinal_cost: float


def _exercise_id(slot) -> str:
    exercise = slot.default_exercise or (slot.members[0] if slot.members else None)
    if exercise is None:
        raise SummaryError(f"slot {slot.id!r} has no default exercise")
    return str(exercise)


def _display(entity: Mapping[str, object], exercise_id: str) -> str:
    return str(entity.get("display") or exercise_id)


def _rir(slot) -> str:
    if slot.rir_low is None:
        return "no RIR"
    if slot.rir_low == slot.rir_high:
        return f"RIR {slot.rir_low}"
    return f"RIR {slot.rir_low}–{slot.rir_high}"


def _slot_work(slot, entities: Mapping[str, Mapping[str, object]]) -> str:
    exercise_id = _exercise_id(slot)
    display = _display(entities.get(exercise_id, {}), exercise_id)
    # Power is quality-limited. The template's RIR value is a fallback, not the operative
    # instruction (DEC-POWER-02); showing it as an RIR target is the defect being fixed.
    effort = "quality stop" if slot.power else _rir(slot)
    return f"{display} {slot.sets}×{slot.reps_low}–{slot.reps_high} @ {effort}"


def _spinal_costs() -> tuple[dict[str, float], set[str], float]:
    rule = load_document().rule("PRG-SPINE-001")
    params = rule.params
    params = registry.spinal_params(rule)
    costs = {str(k): float(v) for k, v in params["costs"].items()}
    excluded = {str(v) for v in params["excluded_patterns"]}
    cap = float(params["cap"])
    return costs, excluded, cap


def _session_spinal_cost(
    slots: Iterable[object],
    entities: Mapping[str, Mapping[str, object]],
    costs: Mapping[str, float],
    excluded: set[str],
) -> float:
    seen: set[str] = set()
    total = 0.0
    for slot in slots:
        exercise_id = _exercise_id(slot)
        if exercise_id in seen:
            continue
        seen.add(exercise_id)
        entity = entities.get(exercise_id, {})
        if not entity.get("high_fatigue_spinal", False):
            continue
        if str(entity.get("pattern")) in excluded:
            continue
        cost = costs.get(exercise_id, entity.get("spinal_cost"))
        if isinstance(cost, (int, float, str)):
            total += float(cost)
    return total


def _emitted_slots(template):
    """First alternative per choose_one group; the summary counts emitted work once."""
    skip = {alt for _g, alts in template.choose_one for alt in alts[1:]}
    return [slot for slot in template.slots if slot.id not in skip]


def session_rows() -> list[SessionRow]:
    entities = exercises.taxonomy().entities
    costs, excluded, _cap = _spinal_costs()
    rows: list[SessionRow] = []
    for session_type in templates.SESSION_TYPES:
        template = templates.SessionTemplate.load(session_type)
        rows.append(
            SessionRow(
                session_type=session_type,
                work=[_slot_work(slot, entities) for slot in _emitted_slots(template)],
                sets=sum(int(slot.sets) for slot in _emitted_slots(template)),
                spinal_cost=_session_spinal_cost(
                    _emitted_slots(template), entities, costs, excluded
                ),
            )
        )
    return rows


def group_for(exercise_id: str) -> str | None:
    """The volume target key of an exercise's pattern, or None if unknown."""
    entity = exercises.taxonomy().entities.get(exercise_id, {})
    pattern = entity.get("pattern")
    if not pattern:
        return None
    return volume_feature.volume_target_key(str(pattern))


def weekly_sets() -> dict[str, float]:
    """Sets per week per volume target key over the six-session cycle.

    Emitted slots only: the first alternative of each `choose_one` group
    stands for the group, and its sets count under its own volume key.
    Keys are ordered by first appearance in the cycle.
    """
    totals: dict[str, float] = {}
    for session_type in CYCLE:
        template = templates.SessionTemplate.load(session_type)
        for slot in _emitted_slots(template):
            exercise_id = _exercise_id(slot)
            label = group_for(exercise_id)
            if label is None:
                raise SummaryError(
                    f"{exercise_id}: no volume target key for the programme summary"
                )
            totals[label] = totals.get(label, 0.0) + float(slot.sets)
    return {label: sets / 2.0 for label, sets in totals.items()}


def choose_one_structure() -> list[str]:
    """Display rows for the structural choose_one groups, derived from templates.

    The resolver treats each group as one joint search unit over its
    alternative collections; this row is display only.
    """
    groups: dict[tuple[str, tuple[str, ...]], list[str]] = {}
    for session_type in templates.SESSION_TYPES:
        template = templates.SessionTemplate.load(session_type)
        for group, alternatives in template.choose_one:
            groups.setdefault((group, alternatives), []).append(session_type)
    return [
        f"`{group}` choose_one in {', '.join(sessions)}: "
        f"{' | '.join(alternatives)}"
        for (group, alternatives), sessions in sorted(groups.items())
    ]


def _format_sets(value: float) -> str:
    return f"{value:g}"


def source_digest() -> str:
    """A stable fingerprint of every config input the summary reads."""
    return config_io.source_digest(
        (
            "session_types", "catalogue", "taxonomy", "volume",
            "programme_rules", "patterns",
        )
    )


def render() -> str:
    """The generated block, including its markers and source digest."""
    rows = session_rows()
    sessions = {row.session_type: row for row in rows}
    totals = weekly_sets()
    total_sets = sum(totals.values())
    week_costs = []
    for start in (0, 3):
        week = CYCLE[start:start + 3]
        week_costs.append(sum(sessions[name].spinal_cost for name in week))
    _costs, _excluded, cap = _spinal_costs()

    lines = [
        BEGIN,
        f"<!-- source:sha256:{source_digest()} -->",
        "",
        "| session type | work | sets | spinal cost |",
        "|---|---|---|---:|",
    ]
    for row in rows:
        work = "; ".join(row.work).replace("|", "\\|")
        lines.append(
            f"| **{row.session_type}** | {work} | {row.sets} | {row.spinal_cost:g} |"
        )
    lines.extend([
        "",
        "Over six sessions (two weeks): squat, hinge, bench+squat, squat, hinge, bench+hinge.",
        f"Planned average is **{_format_sets(total_sets)} working sets/week** across three sessions.",
        "",
        "| volume key | sets/week |",
        "|---|---:|",
    ])
    for label, sets in totals.items():
        lines.append(f"| {label} | {_format_sets(sets)} |")
    lines.append(f"| **total** | **{_format_sets(total_sets)}** |")
    lines.extend([
        "",
        "Slot structure: each `choose_one` group emits exactly one alternative "
        "(the first is shown in the session table and counted under its volume "
        "key above).",
    ])
    lines.extend(f"- {row}" for row in choose_one_structure())
    lines.extend([
        "",
        f"Counted spinal cost: **{week_costs[0]:g}** for the first week "
        f"(squat, hinge, bench+squat) and **{week_costs[1]:g}** for the second "
        f"(squat, hinge, bench+hinge), against a cap of **{cap:g}**.",
        END,
    ])
    return "\n".join(lines)


def extract(text: str) -> str:
    """The block between the markers, markers included."""
    start = text.find(BEGIN)
    end = text.find(END)
    if start < 0 or end < 0 or end < start:
        raise SummaryError("the programme-summary markers are missing from the document")
    return text[start:end + len(END)]


def replace(text: str, block: str) -> str:
    """Replace the marked block, keeping everything around it."""
    old = extract(text)
    return text.replace(old, block, 1)

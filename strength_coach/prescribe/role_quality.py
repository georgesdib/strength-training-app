"""Deterministic role-quality hierarchy for resolver finalists.

This module implements WP6's level-3 comparison. It is deliberately not a composite: every
criterion becomes a small ordinal class, and finalists are compared lexicographically in role
priority order (main, secondary, accessory). Missing data is neutral, never a guess. The
pre-build dwell layer owns repetition and variation; nothing here reads dwell counts or last
used as a quality signal.

The snapshot is response/diagnostic data. It is not a training target and never rewrites a
prescription.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from strength_coach.domain import plan_identity
from strength_coach.domain.athlete_state import suitability_values
from strength_coach.features import demands as demands_feature
from strength_coach.features import volume as volume_feature
from strength_coach.prescribe import selection_tax, templates
from strength_coach.prescribe.models import Prescription
from strength_coach.store import queries
from strength_coach.utils import config_io, exercises, pattern_registry

VERSION = "role-quality-v4"

# Surfaced in the response snapshot. The stimulus rating is an ordinal assumption seeded from
# the evidence-graded local-muscular demand profile; it is not a measured magnitude.
STIMULUS_PROVISIONAL = "stimulus_to_fatigue_uses_provisional_ordinal_stimulus"
STIMULUS_MISSING = "stimulus_to_fatigue_missing_rating"


def config_digest() -> str:
    """Digest of the role-quality class config, so a class change moves the fingerprint."""
    return config_io.document_digest("role_quality")


@dataclass(frozen=True)
class ClassScale:
    """One ordinal class family and its neutral value.

    `tolerance` is only meaningful for the volume scales; it uses the same 15% margin as the
    previous usefulness band and never replaces the weekly volume-band gate. Scales it does
    not apply to carry None (typed absence), never a 0.0 filler.
    """

    classes: Mapping[str, int]
    neutral: int
    tolerance: float | None

    def value(self, name: str) -> int:
        return int(self.classes.get(name, self.neutral))


def _require(raw: Mapping[str, Any], key: str, path: str) -> Any:
    """YAML is authoritative: a missing key is a config error, never a default."""
    if key not in raw or raw[key] is None:
        raise ValueError(f"role-quality config missing required key: {path}")
    return raw[key]


def _criteria(raw: Mapping[str, Any]) -> dict[str, tuple[str, ...]]:
    """Supplied criterion order per role; empty is malformed.

    The order is policy from `resolver-role-quality.v1.yaml`; a
    missing/empty order fails fast rather than falling back to a
    compiled canonical order on either prescription path.
    """
    out: dict[str, tuple[str, ...]] = {}
    for role in ("main", "secondary", "accessory"):
        order = tuple(_require(raw, role, f"criteria.{role}"))
        if not order:
            raise ValueError(f"role-quality config criteria.{role} must not be empty")
        out[role] = order
    return out


def _block(raw: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = _require(raw, key, key)
    if not isinstance(value, Mapping):
        raise ValueError(f"role-quality config key must be a mapping: {key}")
    return value


def _scale(raw: Mapping[str, Any], key: str, *, tolerance_required: bool = False) -> ClassScale:
    block = _block(raw, key)
    classes = _require(block, "classes", f"{key}.classes")
    if tolerance_required:
        tolerance: float | None = float(_require(block, "tolerance", f"{key}.tolerance"))
    elif "tolerance" in block:
        # A tolerance on a non-volume scale is config that would
        # silently do nothing; fail fast instead of ignoring it.
        raise ValueError(f"role-quality config key not applicable: {key}.tolerance")
    else:
        tolerance = None
    return ClassScale(
        classes={str(name): int(value) for name, value in classes.items()},
        neutral=int(_require(block, "missing", f"{key}.missing")),
        tolerance=tolerance,
    )


@dataclass(frozen=True)
class RoleQualityConfig:
    """Thresholds and mappings for evaluating exercise-role quality."""

    role_priority: tuple[str, ...]
    criteria: Mapping[str, tuple[str, ...]]
    specificity: Mapping[str, int]
    #: Neutral specificity class (`specificity.missing` in YAML, required).
    specificity_missing: int
    heavy_band: float
    e1rm_full_days: int
    e1rm_partial_days: int
    #: Ordinal exposure classes (`exposure.classes` in YAML).
    exposure_classes: Mapping[str, int]
    suitability_positive: int
    suitability_unrated: int
    suitability_caution: int
    complementarity: ClassScale
    volume_usefulness: ClassScale
    redundancy: ClassScale
    coverage: ClassScale
    productive_volume: ClassScale
    tax: ClassScale
    tax_mandatory_axes: Mapping[str, tuple[str, ...]]
    stimulus_rubric: Mapping[str, int]
    stimulus_to_fatigue: ClassScale

    @classmethod
    def from_document(cls, raw: Mapping[str, Any] | None) -> RoleQualityConfig:
        """Build from parsed YAML; missing keys fail fast (no code defaults).

        YAML is the sole authority for class values and thresholds, so a
        missing section/key raises naming the path rather than silently
        substituting a compiled-in value.
        """
        if not raw:
            raise ValueError("role-quality config missing required key: role_priority")
        specificity = _block(raw, "specificity")
        exposure = _block(raw, "exposure")
        age = _block(exposure, "e1rm_age_days")
        suitability = _block(raw, "suitability")
        tax = _block(raw, "tax")
        tax_axes = _require(tax, "mandatory_axes", "tax.mandatory_axes")
        stimulus_rubric = _require(_block(raw, "stimulus"), "rubric", "stimulus.rubric")
        criteria = _require(raw, "criteria", "criteria")
        return cls(
            role_priority=tuple(_require(raw, "role_priority", "role_priority")),
            criteria=_criteria(criteria),
            specificity={
                str(k): int(v)
                for k, v in _require(specificity, "classes", "specificity.classes").items()
            },
            specificity_missing=int(
                _require(specificity, "missing", "specificity.missing")
            ),
            heavy_band=float(_require(exposure, "heavy_band", "exposure.heavy_band")),
            e1rm_full_days=int(_require(age, "full", "exposure.e1rm_age_days.full")),
            e1rm_partial_days=int(
                _require(age, "partial", "exposure.e1rm_age_days.partial")
            ),
            exposure_classes={
                str(k): int(v)
                for k, v in _require(exposure, "classes", "exposure.classes").items()
            },
            suitability_positive=int(
                _require(suitability, "explicit_positive", "suitability.explicit_positive")
            ),
            suitability_unrated=int(_require(suitability, "unrated", "suitability.unrated")),
            suitability_caution=int(
                _require(
                    suitability, "eligible_with_caution",
                    "suitability.eligible_with_caution",
                )
            ),
            complementarity=_scale(raw, "complementarity"),
            volume_usefulness=_scale(raw, "volume_usefulness", tolerance_required=True),
            redundancy=_scale(raw, "redundancy"),
            coverage=_scale(raw, "coverage"),
            productive_volume=_scale(raw, "productive_volume", tolerance_required=True),
            tax=_scale(raw, "tax"),
            tax_mandatory_axes={
                str(role): tuple(str(axis) for axis in axes)
                for role, axes in tax_axes.items()
            },
            stimulus_rubric={
                str(k): int(v) for k, v in stimulus_rubric.items()
                if isinstance(v, int)
            },
            stimulus_to_fatigue=_scale(raw, "stimulus_to_fatigue"),
        )

    @classmethod
    def load(cls) -> RoleQualityConfig:
        """Load role-quality configuration from YAML; missing keys fail fast."""
        raw, _source = config_io.load_yaml("role_quality")
        return cls.from_document(raw)


def _slot_role(slot: templates.Slot, main_slot: templates.Slot | None) -> str:
    if slot.power:
        return "power"
    if main_slot is not None and slot.id == main_slot.id:
        return "main"
    if slot.essential:
        return "secondary"
    return "accessory"


def _main_slot(base: templates.SessionTemplate) -> templates.Slot | None:
    if base.main_slot is not None:
        return base.main_slot
    for slot in base.slots:
        if slot.essential and not slot.power:
            return slot
    return None


def _plan_items(plan: Any) -> list[Mapping[str, Any]]:
    """The frozen plan items of a completed workout, ignoring malformed entries."""
    items = plan.get("items") if isinstance(plan, Mapping) else None
    if not isinstance(items, list):
        return []
    return [
        item for item in items
        if isinstance(item, Mapping) and item.get("exercise_id")
    ]


def _plan_slot_by_exercise(plan: Any) -> dict[str, str]:
    """Map a frozen plan item's planned exercise to its template slot id, when frozen.

    Only resolver-built plans store the generated-session snapshot (slot id -> selection), and
    those are the plans minimum-session shaping and reordering can change. A plan without the
    snapshot keeps the positional fallback below.
    """
    notes = plan.get("notes") if isinstance(plan, Mapping) else None
    resolver = notes.get("resolver") if isinstance(notes, Mapping) else None
    generated = resolver.get("generated_session") if isinstance(resolver, Mapping) else None
    if not isinstance(generated, Mapping):
        return {}
    pairs: list[tuple[str, str]] = []
    slots = generated.get("slots")
    if isinstance(slots, list):
        for slot in slots:
            if not isinstance(slot, Mapping):
                continue
            slot_id = slot.get("id")
            exercise_id = slot.get("exercise_id")
            if isinstance(slot_id, str) and isinstance(exercise_id, str):
                pairs.append((slot_id, exercise_id))
    if not pairs:
        assignment = generated.get("assignment")
        if isinstance(assignment, Mapping):
            pairs = [
                (str(slot_id), str(exercise_id))
                for slot_id, exercise_id in assignment.items()
                if slot_id and exercise_id
            ]
    by_exercise: dict[str, str] = {}
    for slot_id, exercise_id in sorted(pairs):
        by_exercise.setdefault(exercise_id, slot_id)
    return by_exercise


def _performed_identity(row: Mapping[str, Any]) -> int | None:
    """The plan slot a performed set replaced, from its own append-only attribution."""
    for column in ("substitutes_plan_item_index", "prescription_item_index"):
        value = row.get(column)
        if value is None:
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


def previous_choices(
    conn,
    *,
    session_type: str,
    before_date: str,
    slot_ids: tuple[str, ...] = (),
) -> dict[int, str]:
    """Exercise actually performed in each slot of the last completed session of this type.

    The plan says what was prescribed; it does not say what the athlete did. A substitution
    (competition squat replaced by belt squat) must count as belt squat exposure, so the source
    is the performed working sets of the completed session, resolved to their original plan
    slot through the set's own attribution (substitutes_plan_item_index, then
    prescription_item_index). Prescribed-but-unperformed items never appear.

    Slot key: the position in today's template when the frozen plan carries the resolver's slot
    snapshot (so shaping/reordering cannot shift identity), otherwise the plan item's frozen
    identity (`order_index`), the same key the previous implementation used. Several working
    sets for one slot resolve to the last one performed, and a set with no attribution (legacy
    rows) resolves only when exactly one plan item names that exercise. Everything else is
    ignored rather than guessed.
    """
    row = queries.last_completed_workout(conn, session_type=session_type, before_date=before_date)
    if row is None:
        return {}
    import json

    try:
        plan = json.loads(row["plan_json"])
    except (TypeError, ValueError):
        return {}
    items = _plan_items(plan)
    if not items:
        return {}
    by_identity: dict[int, Mapping[str, Any]] = {}
    for position, item in enumerate(items):
        by_identity.setdefault(plan_identity.item_identity(item, position), item)
    slot_by_exercise = _plan_slot_by_exercise(plan)
    slot_index = {slot_id: position for position, slot_id in enumerate(slot_ids)}
    choices: dict[int, str] = {}
    for performed in queries.session_clean_sets(conn, row["workout_id"]):
        if not int(performed.get("is_working_set") or 0):
            continue
        exercise_id = str(performed.get("exercise_id") or "")
        if not exercise_id:
            continue
        identity = _performed_identity(performed)
        item = by_identity.get(identity) if identity is not None else None
        if item is None:
            # Legacy rows carry no attribution: accept only an unambiguous exercise match.
            matches = [
                (plan_identity.item_identity(candidate, position), candidate)
                for position, candidate in enumerate(items)
                if str(candidate.get("exercise_id")) == exercise_id
            ]
            if len(matches) != 1:
                continue
            identity, item = matches[0]
        if identity is None:
            continue
        key = int(identity)
        slot_id = slot_by_exercise.get(str(item.get("exercise_id")))
        if slot_id is not None and slot_id in slot_index:
            key = slot_index[slot_id]
        # Performed order: a slot trained twice in one session reports what was done last.
        choices[key] = exercise_id
    return choices


def _pattern(exercise_id: str | None, taxonomy: Mapping[str, Mapping[str, Any]]) -> str | None:
    if not exercise_id:
        return None
    value = taxonomy.get(str(exercise_id), {}).get("pattern")
    return str(value) if value else None


def _specificity_class(
    exercise_id: str,
    previous: str | None,
    taxonomy: Mapping[str, Mapping[str, Any]],
    config: RoleQualityConfig,
) -> int:
    """Exact lift, then same pattern, then another permitted pattern.

    Issue #113 stage 2 removed the lift-group family class; there is no
    intermediate grouping between pattern identity and another pattern.
    """
    if previous is None:
        return config.specificity_missing
    if exercise_id == previous:
        return config.specificity.get("same_lift", 3)
    pattern = taxonomy.get(exercise_id, {}).get("pattern")
    previous_pattern = taxonomy.get(previous, {}).get("pattern")
    if pattern is not None and pattern == previous_pattern:
        return config.specificity.get("same_pattern", 1)
    if pattern is None or previous_pattern is None:
        return config.specificity_missing
    return config.specificity.get("other_permitted_pattern", 0)


def _exposure_class(item: Any, config: RoleQualityConfig) -> int:
    intensity = getattr(item, "intensity", None)
    quality = getattr(item, "e1rm_quality", None)
    age = getattr(item, "e1rm_age_days", None)
    classes = config.exposure_classes
    if intensity is None or quality is None:
        return int(classes["missing"])
    if float(intensity) < config.heavy_band:
        return int(classes["below_band"])
    if quality == "ok" and age is not None and int(age) <= config.e1rm_full_days:
        return int(classes["full"])
    if age is not None and int(age) <= config.e1rm_partial_days:
        return int(classes["partial"])
    return int(classes["below_band"])


def _suitability_class(exercise_id: str, suitability: Mapping[str, Mapping[str, Any]], config: RoleQualityConfig) -> int:
    rating = suitability.get(exercise_id)
    if rating is None:
        return config.suitability_unrated
    flags = suitability_values(rating)
    if flags["can_do"] and not flags["feels_bad"] and flags["will_do"]:
        return config.suitability_positive
    return config.suitability_caution


def _group_after(
    panel: Mapping[str, Any],
    pattern: str | None,
    registry: pattern_registry.PatternRegistry | None = None,
) -> tuple[float, float] | None:
    """Return (after, target) for the pattern's ledger group, or None when unusable.

    `None` is the neutral state: a missing pattern, a missing panel group or a group without
    a positive target is not evidence of either a deficit or a surplus.
    """
    if not pattern:
        return None
    groups = panel.get("groups") or {}
    group = groups.get(volume_feature.volume_target_key(pattern, registry=registry))
    if not isinstance(group, Mapping):
        return None
    try:
        target = float(group.get("target") or 0.0)
        after = float(group.get("after") or 0.0)
    except (TypeError, ValueError):
        return None
    if target <= 0.0:
        return None
    return after, target


def _volume_contribution_class(
    after: float,
    target: float,
    contribution: int,
    scale: ClassScale,
) -> int:
    """Classify a candidate's marginal volume against its own pattern target.

    The weekly band remains a gate outside this module. Here the candidate's prescribed sets
    are removed from the post-session group volume, so "fills a deficit" means the group was
    below target before this candidate, not merely that the pattern exists. A candidate that
    pushes the group materially past target is not rewarded as a deficit filler.
    """
    if target <= 0.0 or after <= 0.0 or contribution <= 0:
        return scale.neutral
    if scale.tolerance is None:
        raise ValueError("volume class scale is missing its tolerance")
    tolerance = max(0.0, scale.tolerance)
    before = max(0.0, after - float(contribution))
    if before >= target:
        return scale.value("redundant")
    if after <= target * (1.0 + tolerance):
        return scale.value("fills_deficit")
    return scale.value("within_target")


def _complementarity_class(
    exercise_id: str,
    main_exercise_id: str | None,
    main_pattern: str | None,
    taxonomy: Mapping[str, Mapping[str, Any]],
    config: RoleQualityConfig,
    registry: pattern_registry.PatternRegistry | None = None,
) -> int:
    """Compare the candidate's pattern/volume key with the selected main lift.

    The volume target key (configured `volume_key` per pattern) is the
    grouping: it keeps, for example, a split squat from counting as a
    complement to a bilateral squat. Missing taxonomy is neutral.
    Primary-muscle overlap is judged by redundancy, not here.
    """
    scale = config.complementarity
    pattern = _pattern(exercise_id, taxonomy)
    if main_pattern is None or pattern is None:
        return scale.neutral
    if pattern == main_pattern:
        return scale.value("same_pattern")
    if volume_feature.volume_target_key(
        pattern, registry=registry
    ) == volume_feature.volume_target_key(main_pattern, registry=registry):
        return scale.value("same_pattern")
    return scale.value("complementary")


def _redundancy_class(
    exercise_id: str,
    other_exercises: tuple[str, ...],
    taxonomy: Mapping[str, Mapping[str, Any]],
    config: RoleQualityConfig,
    registry: pattern_registry.PatternRegistry | None = None,
) -> int:
    """Compare the candidate with the main and the other selected exercises.

    The class is not a prescribed-set check: positive sets are not evidence of redundancy.
    A duplicate pattern or volume target key is redundant; sharing a
    primary muscle without duplicating a pattern is a partial overlap; otherwise the
    candidate contributes a complementary stimulus. Missing classification data is neutral.
    """
    scale = config.redundancy
    pattern = _pattern(exercise_id, taxonomy)
    if pattern is None:
        return scale.neutral
    candidate_muscles = {
        str(muscle)
        for muscle in (taxonomy.get(exercise_id, {}).get("primary_muscles") or ())
    }
    comparable = False
    partial = False
    duplicate = False
    for other in other_exercises:
        if other == exercise_id:
            comparable = True
            duplicate = True
            break
        other_pattern = _pattern(other, taxonomy)
        if other_pattern is not None:
            comparable = True
            if (
                pattern == other_pattern
                or volume_feature.volume_target_key(pattern, registry=registry)
                == volume_feature.volume_target_key(other_pattern, registry=registry)
            ):
                duplicate = True
                break
        other_muscles = {
            str(muscle)
            for muscle in (taxonomy.get(other, {}).get("primary_muscles") or ())
        }
        if candidate_muscles and other_muscles:
            comparable = True
            if candidate_muscles & other_muscles:
                partial = True
    if duplicate:
        return scale.value("duplicate")
    if not comparable:
        return scale.neutral
    if partial:
        return scale.value("partial_overlap")
    return scale.value("complementary")


def _coverage_class(
    exercise_id: str,
    other_exercises: tuple[str, ...],
    taxonomy: Mapping[str, Mapping[str, Any]],
    config: RoleQualityConfig,
    registry: pattern_registry.PatternRegistry | None = None,
) -> int:
    """Classify whether the accessory's pattern/volume key is already covered.

    The candidate's own slot is already excluded by the caller, so an accessory cannot cover
    itself. Pattern or volume target key supplied by other selected work is covered, so
    optional pushups (horizontal_push key) and kettlebell swings (hinge key) may be judged
    covered by main work (accepted, issue #113 stage 2). Primary-muscle overlap alone does
    not cover a pattern; that is redundancy's partial-overlap input. Missing taxonomy on
    the candidate is neutral, and missing taxonomy on every other exercise cannot establish
    a new uncovered pattern.
    """
    scale = config.coverage
    pattern = _pattern(exercise_id, taxonomy)
    if pattern is None:
        return scale.neutral
    key = volume_feature.volume_target_key(pattern, registry=registry)
    comparable = False
    for other in other_exercises:
        other_pattern = _pattern(other, taxonomy)
        if other_pattern is None:
            continue
        comparable = True
        if other_pattern == pattern or volume_feature.volume_target_key(
            other_pattern, registry=registry
        ) == key:
            return scale.value("covered")
    if not comparable:
        return scale.neutral
    return scale.value("uncovered")


_STIMULUS_LABELS = {3: "high", 2: "moderate", 1: "low"}
_FATIGUE_LABELS = {3: "low", 2: "moderate", 1: "high"}


def _local_muscular_level(
    demands: Mapping[str, Any] | demands_feature.DemandCatalogue | None,
    exercise_id: str,
) -> str:
    """Read the local-muscular level from a validated catalogue or a merged document."""
    if demands is None:
        return "unknown"
    level = getattr(demands, "level", None)
    if callable(level):
        return str(level(exercise_id, "local_muscular"))
    if isinstance(demands, Mapping):
        raw_exercises = demands.get("exercises")
        entry = (
            raw_exercises.get(exercise_id)
            if isinstance(raw_exercises, Mapping)
            else None
        )
        claim = entry.get("local_muscular") if isinstance(entry, Mapping) else None
        value = claim.get("level") if isinstance(claim, Mapping) else None
        return str(value) if value else "unknown"
    return "unknown"


def stimulus_rating(
    exercise_id: str,
    *,
    entities: Mapping[str, Mapping[str, Any]],
    demands: Mapping[str, Any] | demands_feature.DemandCatalogue | None,
    config: RoleQualityConfig,
) -> int | None:
    """Derive one provisional 1-3 stimulus rating from the current catalogue.

    The rating is a rubric function of the evidence-graded ``local_muscular`` demand level and
    the taxonomy compound flags. It is not stored per exercise, so a taxonomy or demand edit
    changes the next snapshot without a regeneration step. Unknown demand or an absent rubric
    entry is unknown (None), never a guessed default.
    """
    level = _local_muscular_level(demands, exercise_id)
    if level not in ("low", "moderate", "high"):
        return None
    entity = entities.get(exercise_id) or {}
    # primary_compound is the single compound classification; main_lift is
    # only the tracked reference set (issue #113 stage 2).
    compound = bool(entity.get("primary_compound"))
    if level == "high":
        key = "high_compound" if compound else "high_isolation"
    elif level == "moderate":
        key = "moderate_compound" if compound else "moderate_isolation"
    else:
        key = "low"
    rating = config.stimulus_rubric.get(key)
    return rating if rating in _STIMULUS_LABELS else None


def stimulus_ratings(
    *,
    entities: Mapping[str, Mapping[str, Any]],
    demands: Mapping[str, Any] | demands_feature.DemandCatalogue | None,
    config: RoleQualityConfig,
) -> dict[str, int]:
    """Every rated entity id, sorted, for the resolver input fingerprint."""
    ratings: dict[str, int] = {}
    for exercise_id in sorted(entities):
        rating = stimulus_rating(
            str(exercise_id), entities=entities, demands=demands, config=config,
        )
        if rating is not None:
            ratings[str(exercise_id)] = rating
    return ratings


def _stimulus_inputs(
    exercise_id: str,
    essential: bool,
    tax_config: selection_tax.TaxConfig,
    config: RoleQualityConfig,
    *,
    entities: Mapping[str, Mapping[str, Any]],
    demands: Mapping[str, Any] | demands_feature.DemandCatalogue | None,
) -> tuple[int | None, int | None]:
    """Return (stimulus rating, worst mandatory tax axis), or None when unavailable."""
    stimulus = stimulus_rating(
        exercise_id, entities=entities, demands=demands, config=config,
    )
    tax = tax_config.for_exercise(exercise_id)
    if tax is None:
        return stimulus, None
    axes = config.tax_mandatory_axes.get(
        "essential" if essential else "accessory", ()
    )
    if not axes:
        return stimulus, None
    values = [getattr(tax, axis, None) for axis in axes]
    if any(value is None for value in values):
        return stimulus, None
    return stimulus, max(int(value) for value in values if value is not None)


def _stimulus_to_fatigue_from_inputs(
    stimulus: int | None,
    fatigue: int | None,
    config: RoleQualityConfig,
) -> int:
    """Map the two ordinals through the configured matrix.

    Higher stimulus and lower mandatory-axis cost are better. The matrix deliberately leaves
    the incomparable corners (high stimulus/high cost, moderate/moderate, low/low) at the same
    neutral class instead of inventing a ratio. Missing either input is neutral.
    """
    scale = config.stimulus_to_fatigue
    if stimulus is None or fatigue is None:
        return scale.neutral
    stimulus_label = _STIMULUS_LABELS.get(stimulus)
    if stimulus_label is None:
        return scale.neutral
    if fatigue <= 1:
        fatigue_class = config.tax.value("low")
    elif fatigue == 2:
        fatigue_class = config.tax.value("moderate")
    else:
        fatigue_class = config.tax.value("high")
    fatigue_label = _FATIGUE_LABELS.get(fatigue_class)
    if fatigue_label is None:
        return scale.neutral
    return scale.value(f"{stimulus_label}_{fatigue_label}")


def _stimulus_to_fatigue_class(
    exercise_id: str,
    essential: bool,
    tax_config: selection_tax.TaxConfig,
    config: RoleQualityConfig,
    *,
    entities: Mapping[str, Mapping[str, Any]],
    demands: Mapping[str, Any] | demands_feature.DemandCatalogue | None,
) -> int:
    """Rank productive stimulus against the role-specific mandatory tax axes.

    The stimulus rating is derived from the evidence-graded local-muscular demand profile and
    the taxonomy's primary-compound flag; it is provisional, not a measured magnitude. The
    fatigue side reuses the mandatory tax axes (accessory: axial and skill; essential: axial,
    systemic and skill). Missing either input is neutral.
    """
    stimulus, fatigue = _stimulus_inputs(
        exercise_id, essential, tax_config, config,
        entities=entities, demands=demands,
    )
    return _stimulus_to_fatigue_from_inputs(stimulus, fatigue, config)


@dataclass(frozen=True)
class RoleQualitySnapshot:
    """Resolved role-quality state and evidence for a prescription date."""

    roles: Mapping[str, tuple[dict[str, Any], ...]]
    vector: tuple[Any, ...]
    limitations: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "version": VERSION,
            "roles": {role: [dict(entry) for entry in entries] for role, entries in self.roles.items()},
            "vector": list(self.vector),
            "limitations": list(self.limitations),
        }


def snapshot(
    *,
    conn=None,
    for_date: str,
    base: templates.SessionTemplate,
    assignment: Mapping[str, str],
    prescription: Prescription,
    band_penalty: int,
    intent_penalty: int,
    config: RoleQualityConfig | None = None,
    tax_config: selection_tax.TaxConfig | None = None,
    entities: Mapping[str, Mapping[str, Any]] | None = None,
    demands: Mapping[str, Any] | demands_feature.DemandCatalogue | None = None,
    suitability: Mapping[str, Any] | None = None,
    previous: Mapping[int, str] | None = None,
    previous_slot_ids: tuple[str, ...] | None = None,
    registry: pattern_registry.PatternRegistry | None = None,
) -> RoleQualitySnapshot:
    """Build the role-quality vector for one complete finalist.

    `config`, `tax_config` and `entities` are the build's own documents and taxonomy. A
    caller that holds them passes them, so the quality read never re-reads `config/` or the
    process singleton; an adapter caller that has none keeps the file path.

    `suitability` and `previous` are the two connection-only reads. A document build carries
    both, so it passes them and no connection is needed; an adapter caller passes neither and
    the values come from the store exactly as before. Supplying an empty mapping is meaningful:
    it is the "nothing recorded" state the classes already treat as neutral, not a request to
    fall back to a database.

    `previous` is keyed by *configured-template* position, but `base` may be the resolver's
    shaped template: minimum-session shaping prunes optional slots and reorders nothing, so a
    configured position can name a different slot (or none) here. `previous_slot_ids` is the
    configured template's slot ids in order; when it is supplied the map is remapped by slot
    identity, and a shaped slot with no configured counterpart stays neutral. Passing `None`
    (the adapter path) reads the positions as they are, which is what the connection read
    already keyed them by.
    """
    config = config if config is not None else RoleQualityConfig.load()
    taxonomy = entities if entities is not None else exercises.taxonomy().entities
    demand_data = demands if demands is not None else demands_feature.effective_document()
    tax_config = tax_config if tax_config is not None else selection_tax.TaxConfig.load()
    panel = prescription.notes.get("volume_panel") or {}
    if suitability is None:
        if conn is None:
            raise ValueError(
                "role-quality needs suitability: a document build must carry the ratings it "
                "gathered, because there is no connection to read them from"
            )
        suitability = queries.exercise_suitability(conn, as_of=for_date)
    if previous is None:
        if conn is None:
            raise ValueError(
                "role-quality needs the previous performed choices: a document build must "
                "carry them, because there is no connection to read them from"
            )
        previous = previous_choices(
            conn,
            session_type=base.session_type,
            before_date=for_date,
            slot_ids=tuple(slot.id for slot in base.slots),
        )
    if previous_slot_ids:
        # The carried map names positions in the configured template; this snapshot ranks the
        # shaped template. Remap by slot id so a pruned or synthesised slot cannot shift a
        # performed choice onto a neighbour. A shaped slot with no configured counterpart
        # (an accessory session's synthetic slots) is simply absent and reads neutral.
        by_slot_id = {
            slot_id: previous[position]
            for position, slot_id in enumerate(previous_slot_ids)
            if position in previous
        }
        previous = {
            position: by_slot_id[slot.id]
            for position, slot in enumerate(base.slots)
            if slot.id in by_slot_id
        }
    main_slot = _main_slot(base)
    selected_by_slot = {slot.id: assignment.get(slot.id) for slot in base.slots}
    # Prescription items are positional over emitted slots only; choose_one
    # alternatives that were not chosen emit no item and must not shift positions.
    emitted = [slot for slot in base.slots if selected_by_slot.get(slot.id)]
    items_by_slot = {
        slot.id: item
        for slot, item in zip(
            emitted,
            sorted(prescription.items, key=lambda item: item.order_index),
            strict=False,
        )
    }
    roles_by_slot = {slot.id: _slot_role(slot, main_slot) for slot in base.slots}
    main_exercise = selected_by_slot.get(main_slot.id) if main_slot is not None else None
    main_pattern = _pattern(main_exercise, taxonomy)
    roles: dict[str, list[dict[str, Any]]] = {
        "main": [], "secondary": [], "accessory": []
    }
    limitations: set[str] = set()
    for position, slot in enumerate(base.slots):
        role = roles_by_slot[slot.id]
        if role == "power":
            continue
        exercise_id = selected_by_slot.get(slot.id)
        if exercise_id is None:
            continue
        item = items_by_slot.get(slot.id)
        if item is None:
            limitations.add("missing_item")
            continue
        previous_id = previous.get(position)
        # The candidate's own slot is excluded, so an accessory cannot cover itself and a
        # secondary is never compared with itself. Power work is fixed by its quality stop and
        # is not part of the quality hierarchy.
        other_exercises = tuple(
            other_id
            for other in base.slots
            if other.id != slot.id
            and roles_by_slot[other.id] != "power"
            and (other_id := selected_by_slot.get(other.id)) is not None
        )
        if role == "main":
            classes = {
                "specificity": _specificity_class(exercise_id, previous_id, taxonomy, config),
                "exposure": _exposure_class(item, config),
                "suitability": _suitability_class(exercise_id, suitability, config),
            }
        elif role == "secondary":
            pattern = _pattern(exercise_id, taxonomy)
            group = _group_after(panel, pattern, registry)
            after, target = group if group is not None else (0.0, 0.0)
            volume_class = (
                _volume_contribution_class(
                    after, target, int(getattr(item, "sets", 0) or 0),
                    config.volume_usefulness,
                )
                if group is not None
                else config.volume_usefulness.neutral
            )
            classes = {
                "complementarity": _complementarity_class(
                    exercise_id, main_exercise, main_pattern, taxonomy, config, registry
                ),
                "volume_usefulness": volume_class,
                "redundancy": _redundancy_class(
                    exercise_id, other_exercises, taxonomy, config, registry
                ),
            }
        else:
            pattern = _pattern(exercise_id, taxonomy)
            group = _group_after(panel, pattern, registry)
            after, target = group if group is not None else (0.0, 0.0)
            volume_class = (
                _volume_contribution_class(
                    after, target, int(getattr(item, "sets", 0) or 0),
                    config.productive_volume,
                )
                if group is not None
                else config.productive_volume.neutral
            )
            stimulus, fatigue = _stimulus_inputs(
                exercise_id, slot.essential, tax_config, config,
                entities=taxonomy, demands=demand_data,
            )
            classes = {
                "coverage": _coverage_class(
                    exercise_id, other_exercises, taxonomy, config, registry
                ),
                "productive_volume": volume_class,
                "stimulus_to_fatigue": _stimulus_to_fatigue_from_inputs(
                    stimulus, fatigue, config
                ),
            }
            limitations.add(STIMULUS_PROVISIONAL)
            if stimulus is None or fatigue is None:
                limitations.add(STIMULUS_MISSING)
        roles[role].append({
            "slot_id": slot.id,
            "exercise_id": exercise_id,
            "classes": classes,
        })
    # Flatten in role priority order. Each role's entries are already in slot order, so the
    # comparison is deterministic and never depends on a floating-point composite.
    vector: list[Any] = [int(band_penalty), int(intent_penalty)]
    for role in config.role_priority:
        entries = roles.get(role, [])
        criteria = config.criteria.get(role, ())
        if not entries:
            vector.extend(0 for _ in criteria)
            continue
        for entry in entries:
            # Supplied order only (loader rejects empty); no
            # compiled fallback order restating the YAML.
            vector.extend(-int(entry["classes"].get(name, 0)) for name in criteria)
    return RoleQualitySnapshot(
        roles={role: tuple(values) for role, values in roles.items()},
        vector=tuple(vector),
        limitations=tuple(sorted(limitations)),
    )

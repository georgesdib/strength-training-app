"""Per-region injury signals: evidence for a suitability review, never a clearance.

This replaces the single back-progression summary with a **general** signal plus one per
region (low back, biceps, knee, and any region added to `config/injuries.v1.yaml`).

Four ideas hold it together:

1. **Exposure is measured, not assumed.** A region is loaded by an exercise according to the
   link table in `config/injuries.v1.yaml`; direct/indirect set weights are the YAML
   `load_weights` policy (shipped 2/1). The table is
   a mechanical mapping, not a causal claim (ASSUMPTION-10).
2. **Tolerance needs a reading after the load.** A loaded session counts as *tolerated* only
   when a symptom reading exists in the following window and no flare appears in it. No
   reading means `unverified`, never "tolerated" (AGENTS.md invariant 12).
3. **The window scales with history.** More previous flares means a longer symptom-free
   streak and more tolerated sessions are required, because recurrence is predicted by prior
   episodes (ASSUMPTION-08; da Silva 2019).
4. **A lift can provoke a region without loading it.** The `irritants` clause names lifts whose
   position provokes symptoms while the region is not the loaded tissue. They are excluded at
   any active reading and are never counted as exposure, so they cannot earn tolerated-session
   evidence or widen the deload scope (DEC-INJURY-10, ASSUMPTION-61).

It may recommend; it may never set `exercise_suitability` or clear a constraint
(DEC-BACKSIGNAL-01, DEC-INJURY-01).
"""

from __future__ import annotations

import datetime as dt
import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Any

from strength_coach.domain.symptoms import flare_from
from strength_coach.store import queries
from strength_coach.utils import config_io, exercises, yaml_files

DISCLAIMER = (
    "Not medical clearance. A symptom-free streak is weak evidence; the athlete decides, and "
    "a clinician should be involved if there is doubt."
)

STATUS_UNKNOWN = "unknown"
STATUS_INSUFFICIENT = "insufficient"
STATUS_ACTIVE = "active"
#: The mild tier is YAML policy (`flare_severity.mild_max_level`):
#: availability excludes only direct links for a mild flare; a full
#: flare excludes every linked lift (issue #98 PR 2).
STATUS_MONITORING = "monitoring"
STATUS_REVIEW = "review"

# Aggregate ranking: a live flare outranks a review suggestion, which outranks plain
# monitoring. `insufficient` and `unknown` are the bottom because they say nothing.
_SEVERITY = {
    STATUS_UNKNOWN: 0,
    STATUS_INSUFFICIENT: 1,
    STATUS_MONITORING: 2,
    STATUS_REVIEW: 3,
    STATUS_ACTIVE: 4,
}



class InjuryConfigError(ValueError):
    """The injury configuration is invalid or references something that does not exist."""

    code = "config.injury"


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ExerciseLink:
    """Which exercises a region's loading is read from.

    Every clause is optional and they are ORed. `flags` names taxonomy boolean properties
    (e.g. `high_fatigue_spinal`); a flag that does not exist anywhere in the taxonomy is
    rejected, because it would silently match nothing.
    """

    patterns: tuple[str, ...] = ()
    muscles: tuple[str, ...] = ()
    flags: tuple[str, ...] = ()
    exercises: tuple[str, ...] = ()

    def matches(self, exercise_id: str, props: Mapping[str, Any]) -> bool:
        if exercise_id in self.exercises:
            return True
        pattern = props.get("pattern")
        if pattern is not None and str(pattern) in self.patterns:
            return True
        if any(bool(props.get(flag)) for flag in self.flags):
            return True
        muscles = props.get("primary_muscles") or ()
        return bool(self.muscles and any(str(m) in self.muscles for m in muscles))


@dataclass(frozen=True)
class RegionRule:
    """Configured relationship between an anatomical region and affected lifts."""

    region: str
    label: str
    direct: ExerciseLink
    indirect: ExerciseLink
    #: Lifts that provoke the region without loading it -- a position, not a dose. They are
    #: excluded whenever the region is active, at any flare level, and never enter the exposure
    #: evidence (DEC-INJURY-10). Required: every rule states its provocations, even if empty.
    irritants: ExerciseLink
    base_symptom_free_days: int
    days_per_prior_flare: int
    max_symptom_free_days: int
    base_min_tolerated_sessions: int
    sessions_per_prior_flare: int
    max_min_tolerated_sessions: int
    max_entry_age_days: int
    verify_within_days: int
    min_session_load: int
    # Per-region policy. A region can be logged without joining the injury signal or the local
    # reactive deload. Adding a region to the configuration must not, by itself, start
    # suppressing exercises or easing prescriptions (DEC-SYMPTOM-06).
    signal_enabled: bool = True
    deload_enabled: bool = True
    # Whether athlete attribution may narrow this region's local-deload scope
    # (`policy.attribution_scope`, issue #125). The per-region flag is the authority:
    # the low back ships disabled because MOD-BACK-001 owns its response. Changing it
    # only affects local-deload attribution narrowing, nothing else.
    # Required in the document (issue #125); the default here serves
    # direct construction in tests only.
    attribution_scope_enabled: bool = True
    # Exposure set weights resolved from YAML `load_weights` (issue #125), carried on
    # the rule so every consumer reads the same resolved policy. Required in the
    # document; the defaults here only serve direct construction in tests.
    load_weight_direct: int = 2
    load_weight_indirect: int = 1
    # The one region the back-flare stage reads (`policy.back_flare`
    # in injuries.v1.yaml, issue #98 PR 2). Structural: exactly one
    # region carries it, validated at load.
    back_flare_enabled: bool = False

    def weight(self, exercise_id: str, props: Mapping[str, Any]) -> int:
        if self.direct.matches(exercise_id, props):
            return self.load_weight_direct
        if self.indirect.matches(exercise_id, props):
            return self.load_weight_indirect
        return 0

    def window_days(self, prior_flares: int) -> int:
        return min(
            self.base_symptom_free_days + self.days_per_prior_flare * prior_flares,
            self.max_symptom_free_days,
        )

    def required_sessions(self, prior_flares: int) -> int:
        return min(
            self.base_min_tolerated_sessions
            + self.sessions_per_prior_flare * prior_flares,
            self.max_min_tolerated_sessions,
        )


@dataclass(frozen=True)
class InjuryConfig:
    """Validated symptom-region mappings and signal aggregation settings."""

    regions: Mapping[str, RegionRule]
    # Active-flare load ceiling by link weight (issue #96 PR A), from
    # `load_ceiling` in injuries.v1.yaml. YAML is authoritative and
    # there is no code default: `None` only marks the missing-file
    # empty config (no region exists, signal unknown), and asking it
    # for an active ceiling fails fast in the load guard.
    ceiling_direct: float | None
    ceiling_indirect: float | None
    # The flare severity boundary (`flare_severity`), YAML-authoritative
    # with no code default (issue #98 PR 2). `None` only marks the
    # missing-file empty config. The region whose rule carries
    # `policy.back_flare` (issue #98 PR 2; ceiling ownership) is
    # skipped by the generic ceiling because that stage owns its response.
    flare_mild_max_level: int | None = None
    flare_full_min_level: int | None = None
    # Exposure set weights (`load_weights`, issue #125). `None` only marks the
    # missing-file empty config; a present document must state both, fail-fast.
    load_weight_direct: int | None = None
    load_weight_indirect: int | None = None
    source_path: Path = Path()

    @property
    def back_flare_region(self) -> str | None:
        """The region marked `policy.back_flare`, if configured."""
        for rule in self.regions.values():
            if rule.back_flare_enabled:
                return rule.region
        return None

    @classmethod
    def load(cls, path: str | Path | None = None) -> InjuryConfig:
        source = config_io.document_path("injuries") if path is None else Path(path)
        if not source.exists():
            # A missing file means no region is configured; the signal then says `unknown`
            # rather than pretending the athlete is fine.
            return cls(
                regions=MappingProxyType({}), ceiling_direct=None,
                ceiling_indirect=None, source_path=source,
            )
        body, _source = config_io.read_text("injuries", source)
        # The signal is rebuilt for every projected session; parsing and validating the same
        # file each time is pure waste. The digest keeps an edited file from being cached.
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        return _parse_config(str(source), digest, body)

    @classmethod
    def from_document(
        cls,
        raw: Mapping[str, Any],
        *,
        source: Path | None = None,
        taxonomy: exercises.Taxonomy | None = None,
    ) -> InjuryConfig:
        """Build from an already-parsed document; `load` delegates here."""
        return cls._from_raw(source or Path(), raw, taxonomy=taxonomy)

    @classmethod
    def _from_raw(
        cls,
        source: Path,
        raw: Mapping[str, Any],
        taxonomy: exercises.Taxonomy | None = None,
    ) -> InjuryConfig:
        defaults = raw.get("defaults") or {}
        weights = raw.get("load_weights") or {}
        for key in ("direct", "indirect"):
            value = weights.get(key)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise InjuryConfigError(
                    f"injuries config load_weights.{key} must be a positive "
                    f"integer, got {value!r}"
                )
        taxonomy = taxonomy if taxonomy is not None else exercises.taxonomy()
        known_patterns, known_flags, known_muscles, known_ids = _taxonomy_vocabulary(taxonomy)

        regions: dict[str, RegionRule] = {}
        for name, body in (raw.get("regions") or {}).items():
            region = str(name).strip().lower()
            if region in regions:
                raise InjuryConfigError(f"duplicate region {region!r}")
            if not region:
                raise InjuryConfigError("a region name cannot be empty")
            body = body or {}
            links = body.get("links") or {}
            policy = body.get("policy") or {}
            rule = RegionRule(
                region=region,
                label=str(body.get("label", region.replace("_", " ").title())),
                direct=_link(links.get("direct") or {}, region, known_patterns,
                             known_flags, known_muscles, known_ids),
                indirect=_link(links.get("indirect") or {}, region, known_patterns,
                               known_flags, known_muscles, known_ids),
                irritants=_link(links.get("irritants") or {}, region, known_patterns,
                                known_flags, known_muscles, known_ids),
                base_symptom_free_days=_value(
                    body, defaults, "base_symptom_free_days", 28
                ),
                days_per_prior_flare=_value(body, defaults, "days_per_prior_flare", 14),
                max_symptom_free_days=_value(body, defaults, "max_symptom_free_days", 84),
                base_min_tolerated_sessions=_value(
                    body, defaults, "base_min_tolerated_sessions", 4
                ),
                sessions_per_prior_flare=_value(
                    body, defaults, "sessions_per_prior_flare", 2
                ),
                max_min_tolerated_sessions=_value(
                    body, defaults, "max_min_tolerated_sessions", 12
                ),
                max_entry_age_days=_value(body, defaults, "max_entry_age_days", 14),
                verify_within_days=_value(body, defaults, "verify_within_days", 7),
                min_session_load=_value(body, defaults, "min_session_load", 2),
                signal_enabled=bool(policy.get("signal", True)),
                deload_enabled=bool(policy.get("deload", True)),
                back_flare_enabled=bool(policy.get("back_flare", False)),
                attribution_scope_enabled=_required_policy_bool(
                    policy, region, "attribution_scope"
                ),
                load_weight_direct=int(weights["direct"]),
                load_weight_indirect=int(weights["indirect"]),
            )
            _validate_rule(rule)
            regions[region] = rule

        if not regions:
            raise InjuryConfigError("no regions configured; the signal would say nothing")
        ceiling = raw.get("load_ceiling") or {}
        for key in ("direct", "indirect"):
            if key not in ceiling or ceiling[key] is None:
                raise InjuryConfigError(
                    f"injuries config missing required key: load_ceiling.{key}"
                )
            value = ceiling[key]
            # A ceiling is a load fraction: above 1 it would raise a
            # load on a flaring region, at or below 0 it would erase
            # it. Fail fast rather than clamp (issue #96).
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not 0.0 < float(value) <= 1.0
            ):
                raise InjuryConfigError(
                    f"injuries config load_ceiling.{key} must be in (0, 1], "
                    f"got {value!r}"
                )
        if "excluded_regions" in ceiling:
            raise InjuryConfigError(
                "injuries config load_ceiling.excluded_regions is no longer "
                "supported; the generic ceiling skips the policy.back_flare region"
            )
        severity = raw.get("flare_severity") or {}
        for key in ("mild_max_level", "full_min_level"):
            if key not in severity or severity[key] is None:
                raise InjuryConfigError(
                    f"injuries config missing required key: flare_severity.{key}"
                )
        mild_max = severity["mild_max_level"]
        full_min = severity["full_min_level"]
        # The boundary must split the 0..=3 scale with no gap: a gap
        # or overlap would leave a recorded level with no severity
        # or two. Fail fast rather than guess (issue #98 PR 2).
        if (
            isinstance(mild_max, bool) or not isinstance(mild_max, int)
            or isinstance(full_min, bool) or not isinstance(full_min, int)
            or mild_max < 1 or full_min != mild_max + 1 or full_min > 3
        ):
            raise InjuryConfigError(
                "injuries config flare_severity must split the symptom "
                f"scale with no gap, got mild_max_level={mild_max!r} "
                f"full_min_level={full_min!r}"
            )
        back_regions = [r.region for r in regions.values() if r.back_flare_enabled]
        if len(back_regions) != 1:
            raise InjuryConfigError(
                "injuries config must mark exactly one region "
                f"policy.back_flare, got {back_regions}"
            )
        return cls(
            regions=MappingProxyType(regions),
            ceiling_direct=float(ceiling["direct"]),
            ceiling_indirect=float(ceiling["indirect"]),
            flare_mild_max_level=mild_max,
            flare_full_min_level=full_min,
            load_weight_direct=int(weights["direct"]),
            load_weight_indirect=int(weights["indirect"]),
            source_path=source,
        )


@lru_cache(maxsize=8)
def _parse_config(source_name: str, digest: str, body: str) -> InjuryConfig:
    raw = yaml_files.load_yaml_text(body) or {}
    return InjuryConfig._from_raw(Path(source_name), raw)


def _value(body: Mapping[str, Any], defaults: Mapping[str, Any], key: str,
           fallback: int) -> int:
    if key in body:
        return int(body[key])
    if key in defaults:
        return int(defaults[key])
    return fallback


def _required_policy_bool(
    policy: Mapping[str, Any], region: str, key: str,
) -> bool:
    """One required per-region policy flag, fail-fast (issue #125)."""
    if key not in policy:
        raise InjuryConfigError(
            "injuries config missing required key: "
            f"regions.{region}.policy.{key}"
        )
    value = policy[key]
    if not isinstance(value, bool):
        raise InjuryConfigError(
            f"injuries config regions.{region}.policy.{key} must be a "
            f"boolean, got {value!r}"
        )
    return value


def _link(raw: Mapping[str, Any], region: str, known_patterns: set[str],
          known_flags: set[str], known_muscles: set[str],
          known_ids: set[str]) -> ExerciseLink:
    patterns = tuple(str(p) for p in (raw.get("patterns") or ()))
    flags = tuple(str(f) for f in (raw.get("flags") or ()))
    muscles = tuple(str(m) for m in (raw.get("muscles") or ()))
    ids = tuple(str(e) for e in (raw.get("exercises") or ()))
    unknown = [p for p in patterns if p not in known_patterns]
    if unknown:
        # A typo here would make the region load nothing, which reads as "no exposure".
        raise InjuryConfigError(f"{region}: unknown exercise patterns {unknown}")
    unknown = [f for f in flags if f not in known_flags]
    if unknown:
        raise InjuryConfigError(f"{region}: unknown taxonomy flags {unknown}")
    unknown = [m for m in muscles if m not in known_muscles]
    if unknown:
        raise InjuryConfigError(f"{region}: unknown muscles {unknown}")
    # An id that names nothing would make the region load nothing, which reads as "no
    # exposure" rather than as the typo it is.
    unknown = [e for e in ids if e not in known_ids]
    if unknown:
        raise InjuryConfigError(f"{region}: unknown exercises {unknown}")
    return ExerciseLink(patterns=patterns, muscles=muscles, flags=flags, exercises=ids)


def _validate_rule(rule: RegionRule) -> None:
    positive = {
        "base_symptom_free_days": rule.base_symptom_free_days,
        "max_symptom_free_days": rule.max_symptom_free_days,
        "base_min_tolerated_sessions": rule.base_min_tolerated_sessions,
        "max_min_tolerated_sessions": rule.max_min_tolerated_sessions,
        "max_entry_age_days": rule.max_entry_age_days,
        "verify_within_days": rule.verify_within_days,
        "min_session_load": rule.min_session_load,
    }
    for key, value in positive.items():
        if value <= 0:
            raise InjuryConfigError(f"{rule.region}: {key} must be positive, got {value}")
    for key in ("days_per_prior_flare", "sessions_per_prior_flare"):
        if getattr(rule, key) < 0:
            raise InjuryConfigError(f"{rule.region}: {key} cannot be negative")
    if rule.max_symptom_free_days < rule.base_symptom_free_days:
        raise InjuryConfigError(
            f"{rule.region}: max_symptom_free_days is below base_symptom_free_days"
        )
    if rule.max_min_tolerated_sessions < rule.base_min_tolerated_sessions:
        raise InjuryConfigError(
            f"{rule.region}: max_min_tolerated_sessions is below the base"
        )
    # A region with both consumers switched off never loads anything: it is not in the signal
    # and cannot trigger a deload. Requiring links for it would force an exposure model before
    # there is evidence to build one on.
    needs_links = rule.signal_enabled or rule.deload_enabled
    # Exposure is direct or indirect (weight 2 or 1); an indirect-only region is loadable and
    # must not be rejected just because it has no direct link. An irritant counts too: a region
    # whose only job is excluding a lift that provokes it is coherent, and rejecting it would
    # force a loading link the athlete does not have -- the false claim this clause exists to
    # avoid (DEC-INJURY-10). Such a region can only ever report a flare or plain monitoring,
    # because it has no exposure to build tolerated-session evidence from.
    has_links = bool(
        rule.direct.patterns or rule.direct.muscles
        or rule.direct.flags or rule.direct.exercises
        or rule.indirect.patterns or rule.indirect.muscles
        or rule.indirect.flags or rule.indirect.exercises
        or rule.irritants.patterns or rule.irritants.muscles
        or rule.irritants.flags or rule.irritants.exercises
    )
    if needs_links and not has_links:
        raise InjuryConfigError(
            f"{rule.region}: no direct, indirect or irritant links; it can never load or "
            f"exclude anything"
        )


def _taxonomy_vocabulary(
    taxonomy: exercises.Taxonomy,
) -> tuple[set[str], set[str], set[str], set[str]]:
    patterns: set[str] = set()
    flags: set[str] = set()
    muscles: set[str] = set()
    for entity in taxonomy.entities.values():
        pattern = entity.get("pattern")
        if pattern is not None:
            patterns.add(str(pattern))
        flags.update(str(key) for key in entity)
        muscles.update(str(m) for m in (entity.get("primary_muscles") or ()))
    for _regex, rule in taxonomy.patterns:
        synthetic = rule.get("synthetic") or {}
        if synthetic.get("pattern"):
            patterns.add(str(synthetic["pattern"]))
    return patterns, flags, muscles, set(taxonomy.entities)


# ---------------------------------------------------------------------------
# The signal
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class RegionSignal:
    """Aggregated symptom signal for one anatomical region."""

    region: str
    label: str
    status: str
    summary: str
    symptom_free_days: int | None
    last_flare_on: str | None
    prior_flares: int
    window_days: int
    required_tolerated_sessions: int
    loaded_sessions: int
    tolerated_sessions: int
    unverified_sessions: int
    #: Provoking links only (positional, not load). Exposed to clients because the athlete
    #: should be able to see *why* a lift is gone, but never counted as exposure.
    irritant_exercises: tuple[str, ...]
    flared_sessions: int = 0
    symptomatic_load_sessions: int = 0
    latest_level: int | None = None
    linked_exercises: tuple[str, ...] = ()
    #: Direct links only (the region is the target or a prime mover). Deliberately not part
    #: of as_dict(): it changes availability, not the API payload the clients read.
    direct_exercises: tuple[str, ...] = ()
    recommendation: str | None = None
    #: YAML mild/full boundary the signal was computed under, so
    #: `excluded_exercises` judges mild vs full from policy, not a
    #: compiled-in level. None (hand-built signal) fails safe: an
    #: active region excludes every linked lift.
    mild_max_level: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "region": self.region,
            "label": self.label,
            "status": self.status,
            "summary": self.summary,
            "symptom_free_days": self.symptom_free_days,
            "last_flare_on": self.last_flare_on,
            "prior_flares": self.prior_flares,
            "window_days": self.window_days,
            "required_tolerated_sessions": self.required_tolerated_sessions,
            "loaded_sessions": self.loaded_sessions,
            "tolerated_sessions": self.tolerated_sessions,
            "unverified_sessions": self.unverified_sessions,
            "flared_sessions": self.flared_sessions,
            "symptomatic_load_sessions": self.symptomatic_load_sessions,
            "latest_level": self.latest_level,
            "linked_exercises": list(self.linked_exercises),
            "irritant_exercises": list(self.irritant_exercises),
            "recommendation": self.recommendation,
        }


@dataclass(frozen=True)
class InjurySignal:
    """Combined injury-related signals and affected-lift context for an athlete."""

    status: str
    summary: str
    regions: tuple[RegionSignal, ...] = ()
    ramp_week: int | None = None
    disclaimer: str = DISCLAIMER

    @property
    def active_regions(self) -> tuple[str, ...]:
        return tuple(r.region for r in self.regions if r.status == STATUS_ACTIVE)

    def region(self, name: str) -> RegionSignal | None:
        return next((r for r in self.regions if r.region == name), None)

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "summary": self.summary,
            "ramp_week": self.ramp_week,
            "regions": {r.region: r.as_dict() for r in self.regions},
            "active_regions": list(self.active_regions),
            "disclaimer": self.disclaimer,
        }


def _days_between(start: str, end: str) -> int:
    return (dt.date.fromisoformat(str(end)[:10])
            - dt.date.fromisoformat(str(start)[:10])).days


def _props_for(taxonomy: exercises.Taxonomy, exercise_id: str) -> Mapping[str, Any]:
    entity = taxonomy.entities.get(exercise_id)
    if entity is not None:
        return entity
    # Accessories resolve to `pattern:<family>` slugs that have no entity of their own.
    if exercise_id.startswith("pattern:"):
        return {"pattern": exercise_id.split(":", 1)[1]}
    return {}


def _linked_exercises(
    rule: RegionRule,
    taxonomy: exercises.Taxonomy,
    *,
    direct_only: bool,
) -> tuple[str, ...]:
    """Canonical ids and missing-pattern slugs for one side of the exposure map."""
    ids: set[str] = set()
    for exercise_id, props in taxonomy.entities.items():
        weight = rule.weight(exercise_id, props)
        if weight == 0 or (direct_only and not rule.direct.matches(exercise_id, props)):
            continue
        ids.add(exercise_id)
    covered = {taxonomy.entities[i].get("pattern") for i in ids}
    patterns = set(rule.direct.patterns)
    if not direct_only:
        patterns |= set(rule.indirect.patterns)
    for pattern in patterns:
        if pattern not in covered:
            ids.add(f"pattern:{pattern}")
    return tuple(sorted(ids))


def linked_exercises(rule: RegionRule, taxonomy: exercises.Taxonomy | None = None) -> tuple[str, ...]:
    """Everything that loads this region, direct and indirect, for display and easing.

    Canonical entity ids plus pattern slugs for linked patterns that have no entity of their
    own (rows, curls, swings). Without the slugs, the biceps region would list only pull-ups
    and silently omit every curl.
    """
    return _linked_exercises(
        rule, taxonomy or exercises.taxonomy(), direct_only=False
    )


def direct_linked_exercises(
    rule: RegionRule, taxonomy: exercises.Taxonomy | None = None
) -> tuple[str, ...]:
    """Direct links only: the region is the target or a prime mover there.

    A mild flare excludes just these from availability. Indirect links are still exposure,
    but they are braced/stabilising work that the local deload eases, not a contraindication
    (DEC-INJURY-09).
    """
    return _linked_exercises(
        rule, taxonomy or exercises.taxonomy(), direct_only=True
    )


def irritant_exercises(
    rule: RegionRule, taxonomy: exercises.Taxonomy | None = None
) -> tuple[str, ...]:
    """Everything that provokes this region without loading it.

    Same shape as `linked_exercises` (canonical ids plus pattern slugs for patterns with no
    entity of their own), read from the `irritants` clause instead of the load map. It is
    deliberately not part of `linked_exercises`: that set feeds tolerated-session evidence,
    the region-scoped deload and the soft resolver preference, and a provocation is none of
    those (DEC-INJURY-10).
    """
    taxonomy = taxonomy or exercises.taxonomy()
    link = rule.irritants
    ids = {
        exercise_id
        for exercise_id, props in taxonomy.entities.items()
        if link.matches(exercise_id, props)
    }
    covered = {taxonomy.entities[exercise_id].get("pattern") for exercise_id in ids}
    for pattern in link.patterns:
        if pattern not in covered:
            ids.add(f"pattern:{pattern}")
    return tuple(sorted(ids))


def compute(conn, on_date: str, *, config: InjuryConfig | None = None,
            ramp_week: int | None = None,
            known_as_of: bool = False,
            core_context: Mapping[str, Any] | None = None) -> InjurySignal:
    """Build the general signal and one per configured region.

    ``known_as_of`` additionally requires each symptom entry to have been
    recorded on or before ``on_date`` (by ``created_at``), not merely
    dated on or before it: a reading entered today about last week was
    not knowledge available to a retrospective build for last week, and
    letting it vote there empties pools the athlete actually trained
    from (issue #80 P3 corpus). Default off preserves production
    semantics, where the declared ``logged_on`` date governs.

    With the Rust resolver flag on, entries are also filtered known-as-of and
    each region's active status is reconciled with the core's read-only context
    (known-as-of semantics); the tolerated-session and monitoring/review
    analytics stay Python display output. A caller that already holds the core
    context may pass it as ``core_context``.
    """
    cfg = config if config is not None else InjuryConfig.load()
    if not cfg.regions:
        return InjurySignal(
            STATUS_UNKNOWN, "no injury regions are configured", (), ramp_week
        )
    from strength_coach.prescribe.resolver_settings import ResolverSettings

    rust_enabled = ResolverSettings.load(conn, on_date).rust_enabled
    entries = queries.symptom_entries(conn)
    if known_as_of or rust_enabled:
        entries = [
            entry for entry in entries
            if queries.recorded_day(entry.get("created_at")) <= str(on_date)[:10]
        ]
    taxonomy = exercises.taxonomy()
    signals = tuple(
        _region_signal(conn, rule, entries, on_date, taxonomy,
                       mild_max_level=cfg.flare_mild_max_level)
        for rule in cfg.regions.values()
        if rule.signal_enabled
    )
    if rust_enabled:
        from dataclasses import replace

        from strength_coach.prescribe import rust_context

        if core_context is None:
            core_context = rust_context.read_only_context(conn, on_date)
        core_active = set(core_context.get("active_injury_regions") or ())
        reconciled = []
        for signal in signals:
            if signal.region in core_active:
                reconciled.append(replace(
                    signal, status=STATUS_ACTIVE,
                    summary=("a flare is active under Rust core policy"
                             + (f" (level {signal.latest_level})" if signal.latest_level is not None else "")),
                ))
            elif signal.status == STATUS_ACTIVE:
                reconciled.append(replace(
                    signal, status=STATUS_MONITORING,
                    summary="no active flare under Rust core policy; monitoring evidence retained",
                ))
            else:
                reconciled.append(signal)
        signals = tuple(reconciled)
    return InjurySignal(
        status=_aggregate_status(signals),
        summary=_aggregate_summary(signals),
        regions=signals,
        ramp_week=ramp_week,
    )


def excluded_exercises(signal: InjurySignal) -> frozenset[str]:
    """Exercises selection and availability must refuse for the signal's active regions.

    A full flare (level 2-3) excludes everything the region's exposure map links, direct and
    indirect, because the athlete reported more than a slight response. A mild flare
    (level 1) excludes only the direct links: the region is the target or a prime mover
    there, while an indirect link is braced/stabilising work the local deload eases. That
    keeps a mild reading from deleting an entire session family -- a shoulder reading once
    removed every pull -- and it lets the level-1 back tier and the regional deload act on a
    session instead of there being none (DEC-INJURY-09).

    Irritants are ungraded: a provoked lift is excluded at any active reading, because the
    mechanism is the position and repeating it at a lighter load does not dodge it
    (DEC-INJURY-10). They carry no exposure, so adding one never changes tolerated-session
    evidence or the deload scope.

    Non-active regions add nothing. An active region with no recorded level is treated as a
    full flare, so a missing field fails safe rather than opening.
    """
    terms: set[str] = set()
    for region in signal.regions:
        if region.status != STATUS_ACTIVE:
            continue
        terms.update(region.irritant_exercises)
        if (
            region.latest_level is not None
            and region.mild_max_level is not None
            and region.latest_level <= region.mild_max_level
        ):
            terms.update(region.direct_exercises)
        else:
            terms.update(region.linked_exercises)
    return frozenset(terms)


def _aggregate_status(signals: Iterable[RegionSignal]) -> str:
    signals = tuple(signals)
    if not signals:
        return STATUS_UNKNOWN
    return max((s.status for s in signals), key=lambda status: _SEVERITY[status])


def _aggregate_summary(signals: Iterable[RegionSignal]) -> str:
    signals = tuple(signals)
    by_status: dict[str, list[str]] = {}
    for signal in signals:
        by_status.setdefault(signal.status, []).append(signal.label)
    if STATUS_ACTIVE in by_status:
        return "flaring: " + ", ".join(by_status[STATUS_ACTIVE])
    if STATUS_REVIEW in by_status:
        return "review suggested for: " + ", ".join(by_status[STATUS_REVIEW])
    if STATUS_MONITORING in by_status:
        return "monitoring: " + ", ".join(by_status[STATUS_MONITORING])
    if STATUS_INSUFFICIENT in by_status:
        return "no recent symptom entry: " + ", ".join(by_status[STATUS_INSUFFICIENT])
    return "no symptom entries, so nothing can be said"


def _region_signal(conn, rule: RegionRule, entries: list[dict], on_date: str,
                   taxonomy: exercises.Taxonomy,
                   mild_max_level: int | None = None) -> RegionSignal:
    region_entries = _dedupe_entries([
        e for e in entries
        if str(e["region"]).lower() == rule.region and str(e["logged_on"]) <= on_date
    ])
    linked = linked_exercises(rule, taxonomy)
    direct = direct_linked_exercises(rule, taxonomy)
    # Provocations are not exposure: they exclude, and nothing else reads them.
    provoked = irritant_exercises(rule, taxonomy)
    if not region_entries:
        return RegionSignal(
            region=rule.region, label=rule.label, status=STATUS_UNKNOWN,
            summary="no symptom entries for this region",
            symptom_free_days=None, last_flare_on=None, prior_flares=0,
            window_days=rule.window_days(0),
            required_tolerated_sessions=rule.required_sessions(0),
            loaded_sessions=0, tolerated_sessions=0, unverified_sessions=0,
            latest_level=None, linked_exercises=linked, direct_exercises=direct,
            irritant_exercises=provoked, mild_max_level=mild_max_level,
        )

    latest = region_entries[-1]
    latest_level = int(latest["level"])
    age = _days_between(str(latest["logged_on"]), on_date)
    flares = [e for e in region_entries if flare_from(int(e["level"]))]
    last_flare = str(flares[-1]["logged_on"]) if flares else None
    episodes = _flare_episodes(region_entries)
    # An episode is a run of flare readings with no level-0 between; a continuation reading is
    # the same episode. The current episode (latest reading is a flare) is not a *prior* one,
    # and its loaded window starts at its first reading, not at the latest (DEC-SYMPTOM-09).
    completed_episodes = len(episodes) - 1 if latest_level > 0 and episodes else len(episodes)
    prior_flares = max(0, completed_episodes)
    window = rule.window_days(prior_flares)
    required = rule.required_sessions(prior_flares)

    if latest_level > 0:
        streak = 0
        streak_summary = f"latest reading is level {latest_level}; no clean streak"
    else:
        start = last_flare or str(region_entries[0]["logged_on"])
        streak = max(0, _days_between(start, on_date))
        streak_summary = f"{streak} days since the last flare (or first clean entry)"

    if latest_level > 0 and episodes:
        start = str(episodes[-1][0]["logged_on"])
    else:
        start = last_flare or str(region_entries[0]["logged_on"])
    loaded = loaded_dates_for(conn, rule, start, on_date, taxonomy)
    states = {day: _exposure_state(rule, region_entries, day) for day in loaded}
    tolerated = sum(1 for state in states.values() if state == "tolerated")
    flared = sum(1 for state in states.values() if state == "flared")
    symptomatic = sum(1 for state in states.values() if state == "symptomatic_load")
    unverified = len(loaded) - tolerated - flared - symptomatic

    base: dict[str, Any] = dict(
        region=rule.region, label=rule.label,
        symptom_free_days=streak, last_flare_on=last_flare, prior_flares=prior_flares,
        window_days=window, required_tolerated_sessions=required,
        loaded_sessions=len(loaded), tolerated_sessions=tolerated,
        unverified_sessions=unverified, flared_sessions=flared,
        symptomatic_load_sessions=symptomatic, latest_level=latest_level,
        linked_exercises=linked, direct_exercises=direct,
        irritant_exercises=provoked, mild_max_level=mild_max_level,
    )

    if age > rule.max_entry_age_days:
        return RegionSignal(
            status=STATUS_INSUFFICIENT,
            summary=(f"last entry is {age} days old; log a reading to make this meaningful "
                     f"({streak_summary})"),
            **base,
        )

    current_flare = flare_from(latest_level)
    if current_flare:
        return RegionSignal(
            status=STATUS_ACTIVE,
            summary=f"a flare is active (level {latest_level} on {latest['logged_on']})",
            **base,
        )

    if streak >= window and tolerated >= required:
        return RegionSignal(
            status=STATUS_REVIEW,
            summary=(f"{streak} symptom-free days with {tolerated} loaded sessions with no "
                     f"flare recorded in the follow-up window "
                     f"(window {window} days, need {required})"),
            recommendation=(
                "consider reviewing the suitability of the lifts that load this region; "
                "the athlete still decides"
            ),
            **base,
        )

    return RegionSignal(
        status=STATUS_MONITORING,
        summary=(f"{streak_summary}; {tolerated}/{required} loaded sessions with no flare "
                 f"recorded in the follow-up window (window {window} days)"),
        **base,
    )


def loaded_dates_for(conn, rule: RegionRule, start: str, on_date: str,
                     taxonomy: exercises.Taxonomy) -> dict[str, int]:
    """Region load per training date: sum of (working sets x exercise weight).

    Public because the local deload policy needs the same exposure model: a session counts as
    an exposure for a region only when the weighted working sets reach ``min_session_load``.
    Two implementations of "which session loaded this region" would eventually disagree.
    """
    rows = conn.execute(
        "SELECT occurred_on, exercise_id, COUNT(*) AS n FROM clean_set "
        "WHERE occurred_on >= ? AND occurred_on <= ? AND is_working_set = 1 "
        "AND voided = 0 AND NOT EXISTS (SELECT 1 FROM session sess WHERE sess.session_id = clean_set.session_id AND sess.voided = 1) AND NOT EXISTS (SELECT 1 FROM clean_set child "
        "WHERE child.supersedes_id = clean_set.set_id) "
        "GROUP BY occurred_on, exercise_id",
        (start, on_date),
    ).fetchall()
    load: dict[str, int] = {}
    for row in rows:
        exercise_id = str(row["exercise_id"])
        weight = rule.weight(exercise_id, _props_for(taxonomy, exercise_id))
        if weight:
            load[str(row["occurred_on"])] = load.get(str(row["occurred_on"]), 0) + (
                int(row["n"]) * weight
            )
    return {day: value for day, value in load.items() if value >= rule.min_session_load}


def _dedupe_entries(entries: list[dict]) -> list[dict]:
    """Latest row wins for each (date, timing) inside the signal.

    The symptom log is append-only, so a correction is a later row. Other consumers keep
    the full history; the signal must not let a superseded flare or clean row vote.
    """
    latest: dict[tuple[str, str], dict] = {}
    for entry in entries:
        key = (str(entry["logged_on"])[:10], str(entry["timing"]))
        current = latest.get(key)
        if current is None or int(entry["log_id"]) > int(current["log_id"]):
            latest[key] = entry
    return sorted(
        latest.values(),
        key=lambda item: (str(item["logged_on"])[:10], int(item["log_id"])),
    )


def _flare_episodes(entries: list[dict]) -> list[list[dict]]:
    """Split ordered readings into flare episodes; a level-0 reading ends a run.

    A flare logged on a later day while the region is still flaring is a continuation of the
    same episode, not a second flare. The streak/loaded window and the prior-flare scaling use
    episodes, not rows, so a continuation cannot reset the recovery evidence or inflate the
    review bar (DEC-SYMPTOM-09).
    """
    episodes: list[list[dict]] = []
    run: list[dict] = []
    for entry in entries:
        if flare_from(int(entry["level"])) is True:
            run.append(entry)
        elif run:
            episodes.append(run)
            run = []
    if run:
        episodes.append(run)
    return episodes


def _exposure_state(rule: RegionRule, entries: list[dict], day: str) -> str:
    """Classify one loaded date: tolerated, flared, symptomatic load or unverified.

    Follow-up is any later reading through the window, plus a same-day post-session reading.
    A same-day pre-session reading precedes the load, so it cannot verify it; if it is a
    flare, the session was loaded while already symptomatic and is not tolerated.
    """
    end = (dt.date.fromisoformat(day[:10])
           + dt.timedelta(days=rule.verify_within_days)).isoformat()
    followups = [
        entry for entry in entries
        if (day < str(entry["logged_on"])[:10] <= end)
        or (
            str(entry["logged_on"])[:10] == day
            and str(entry["timing"]) == "post_session"
        )
    ]
    if any(flare_from(int(e["level"])) for e in followups):
        return "flared"
    same_day_pre = [
        entry for entry in entries
        if str(entry["logged_on"])[:10] == day
        and str(entry["timing"]) == "pre_session"
    ]
    if any(flare_from(int(e["level"])) for e in same_day_pre):
        return "symptomatic_load"
    if followups:
        return "tolerated"
    return "unverified"

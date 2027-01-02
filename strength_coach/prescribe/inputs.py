"""The prescription engine's explicit input document.

`build_prescription(conn, ...)` reads three things the caller never passes: the SQLite
connection, the `config/` directory and (in one narrow path) the clock. This module defines the
document that replaces all three, so the engine can be called with data alone.

Scope note: this is an **internal seam**, not a published contract. It is versioned by
`SCHEMA_VERSION` so a stored document can be rejected rather than misread, but it is not a
compatibility surface for external consumers.

The document is deliberately one object with nested types rather than several. One object is
simpler to hash, simpler to pass to the forecast's twelve builds, and makes "which inputs did
this prescription use" a single question.

The document is immutable by construction. Every container it owns is recursively frozen
(`MappingProxyType`, tuples, frozensets), so a caller that keeps the list or mapping it passed
cannot change a document after construction. The result is load-bearing: if a caller could
mutate an input, two builds from one document could disagree and the fingerprint would stop
describing the build.

Pandas frames cannot be frozen: there is no read-only DataFrame, and a mapping proxy cannot
wrap one. The document therefore owns a private deep copy of every frame it carries and treats
those copies as read-only by contract; the core must never write to them. The same contract
covers the opaque value objects the adapter computes (statuses, signals, reports): they are
carried as values and are not rewritten here, because rewriting a foreign value object would
trade one mutation surface for another.

Nothing here reads a database, a file or the clock. Construction is the caller's job; see
`gather.py` for the adapter that builds one from a live connection.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from strength_coach.prescribe.canonical import canonical_json, content_digest

# Bumped when the document's shape changes in a way an older reader would misread. A stored
# document carrying a different version is rejected, never coerced.
SCHEMA_VERSION = "prescription-inputs-v12"


class PrescriptionInputsError(ValueError):
    """The input document is malformed, incomplete or from an unsupported schema version."""

    code = "input.invalid"


def _freeze(value: Any) -> Any:
    """Recursively freeze mappings and sequences so an input document cannot be mutated.

    A frozen document is what makes the boundary trustworthy: if a caller could mutate the
    config after construction, two builds from one document could disagree, and the input hash
    would no longer describe the build.
    """
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_freeze(item) for item in value)
    return value


def unfreeze(value: Any) -> Any:
    """Plain JSON-compatible data for a value the document froze.

    The document's containers are `MappingProxyType`, `tuple` and `frozenset`, none of which a
    `json.dumps` call accepts as a mapping. Build output that carries a document value (the
    recovery guard reaches `notes["recovery_guard"]`) unwraps a copy at that boundary: the
    document stays frozen and the stored plan stays plain data, and neither aliases the other.
    """
    if isinstance(value, Mapping):
        return {key: unfreeze(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [unfreeze(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return [unfreeze(item) for item in sorted(value, key=repr)]
    return value


def _copy_frame(value: Any) -> Any:
    """A private copy of one pandas frame, or `value` unchanged for anything else.

    A frame cannot be frozen, so construction takes a deep copy instead. That is what makes
    the caller's retained reference harmless: mutating the frame it passed cannot change the
    document or its fingerprint. `DataFrame.copy(deep=True)` copies the block data but not
    Python objects held in object-dtype cells; those are read-only by contract too.
    """
    if value is None:
        return None
    import pandas as pd

    if isinstance(value, pd.DataFrame):
        return value.copy(deep=True)
    return value


@dataclass(frozen=True)
class ConfigBundle:
    """Every configuration document the engine reads, pre-parsed.

    The documents are held as parsed mappings rather than paths because a path is an ambient
    dependency: it resolves through the working tree, and a file edited between two builds would
    silently change the second one.

    `volume` is the **merged** document, including any `volume.local.yaml` overlay. The overlay is
    part of the input, not ambient state, so the core must never re-read it.
    """

    thresholds: Mapping[str, Any]
    volume: Mapping[str, Any]
    volume_indirect: Mapping[str, Any]
    warmup: Mapping[str, Any]
    minimum_session: Mapping[str, Any]
    role_quality: Mapping[str, Any]
    selection_comparability: Mapping[str, Any]
    selection_tax: Mapping[str, Any]
    technique_throttle: Mapping[str, Any]
    undulation: Mapping[str, Any]
    collections: Mapping[str, Any]
    programme_rules: Mapping[str, Any]
    # The feature layer's documents. They are separate fields rather than one blob so a reader
    # can tell at a glance which document a value came from, and so a missing one fails loudly.
    deload: Mapping[str, Any]
    decay: Mapping[str, Any]
    continuity: Mapping[str, Any]
    fatigue: Mapping[str, Any]
    guard: Mapping[str, Any]
    # Rep- scheme and acute:chronic exposure documents, also read by name today.
    schemes: Mapping[str, Any]
    exposure_ratio: Mapping[str, Any]
    # The session-template document travels as its exact text, not a parsed mapping: the
    # template's provenance digest is a SHA-256 of those bytes, and re-serialising the mapping
    # would not reproduce it.
    session_types: str
    # The resolver policy and the rule constitution, likewise carried as exact text so their
    # provenance digests survive.
    resolver_policy: str
    rule_document: str
    # The recent-stress settings. Optional so a v6 document saved before this field existed
    # still parses; a gathered document always carries it.
    stress: Mapping[str, Any] | None = None
    # The injury-region document. Optional for the same reason; gathered documents carry it.
    injuries: Mapping[str, Any] | None = None
    # The injury-preference document; optional for the same reason.
    injury_preference: Mapping[str, Any] | None = None
    # The legacy advisory-selection document. Optional so a document saved before Slice B still
    # parses; a gathered document always carries it, and a document build reads it through
    # `DocumentView` like the other selector documents.
    selection: Mapping[str, Any] | None = None
    # Pattern registry (enablement + power_patterns). Optional so old saved documents parse;
    # gathered documents always carry it and enablement reads it, never the file.
    patterns: Mapping[str, Any] | None = None
    # Committed setting defaults, read here for `suitability_defaults`. Optional so old saved
    # documents parse; gathered documents always carry it.
    settings_defaults: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        for info in fields(self):
            object.__setattr__(self, info.name, _freeze(getattr(self, info.name)))


@dataclass(frozen=True)
class CatalogueInputs:
    """Exercise taxonomy, demands and overrides, pre-parsed.

    Held separately from `ConfigBundle` because the catalogue is large and changes on its own
    cadence; a caller that already has one should not rebuild it per prescription.
    """

    taxonomy: Mapping[str, Any]
    demands: Mapping[str, Any]
    overrides: Mapping[str, Any]

    def __post_init__(self) -> None:
        for info in fields(self):
            object.__setattr__(self, info.name, _freeze(getattr(self, info.name)))


@dataclass(frozen=True)
class ProfileInputs:
    """The athlete profile row and the resolved settings registry values for one date.

    `values` is the flattened registry key/value mapping (`resolver.enabled`,
    `resolver.dwell.target`, …) that `settings_profile.resolved_registry` produces. Holding
    the flattened form rather than the raw overrides means the core never has to know how
    defaults and overrides merge.
    """

    profile_id: int | None
    max_session_minutes: int | None
    values: Mapping[str, Any]
    overrides: Mapping[str, Any] = field(default_factory=dict)
    #: The feature policies the core resolved for the same date (`core_config`).
    policies: Mapping[str, Any] = field(kw_only=True)

    def __post_init__(self) -> None:
        object.__setattr__(self, "values", _freeze(self.values))
        object.__setattr__(self, "policies", _freeze(self.policies))
        object.__setattr__(self, "overrides", _freeze(self.overrides))


@dataclass(frozen=True)
class DatedStateInputs:
    """Dated context fields as they stood on the build date.

    Mirrors `rules.context.DatedState`, which is already the single place the point-in-time rule
    lives. Duplicating the fields here rather than importing that dataclass keeps this module
    free of a `rules` dependency, so the boundary does not drag the rule engine in with it.
    """

    symptom_flare: bool | None = None
    symptom_level: int | None = None
    symptom_on: str | None = None
    block_week_index: int | None = None
    gap_days: int | None = None


@dataclass(frozen=True)
class HistoryInputs:
    """The enriched training history the build reads.

    `sets` and `sessions` are the two frames `rules.context.History` carries. They are typed
    `Any` because the engine consumes them as pandas frames and converting them to records here
    would change the arithmetic; the JSON representation handles them structurally (see
    `canonical.py`).

    Both frames are copied at construction. The document owns the copies, so a caller that
    retains and mutates the frames it passed cannot change the document or its fingerprint.
    """

    sets: Any
    sessions: Any

    def __post_init__(self) -> None:
        object.__setattr__(self, "sets", _copy_frame(self.sets))
        object.__setattr__(self, "sessions", _copy_frame(self.sessions))


#: `DerivedInputs` fields that are pandas frames rather than JSON data. They cannot be frozen,
#: so construction copies them; every other field is recursively frozen.
_FRAME_FIELDS = frozenset({"same_date_sessions", "sessions", "clean_sets"})


@dataclass(frozen=True)
class DerivedInputs:
    """The dated decisions and reads a build makes once and reuses.

    These are the reads the build still performed through `StoreView` after the document was
    gathered. Carrying them here is what lets `build_from_inputs` be a function of its argument:
    the adapter resolves each one from the store, and the core consumes it as data.

    Every field is the value the corresponding `StoreView` read returns, so a build from a
    document and a build through the adapter cannot disagree about them.

    The block is frozen like the rest of the document: mappings become `MappingProxyType` and
    lists and sets become tuples and frozensets, recursively. Its three frame fields are
    copied instead, because pandas frames cannot be frozen. The copied frames are read-only
    by contract; the core never writes to them.
    """

    #: The required positive session-time target (`time_fit.required_target`).
    required_minutes: int
    #: The session recorded on the build date, if any (a revision).
    same_date_sessions: Any = None
    #: The athlete profile in force on the date, or None when none is recorded.
    profile: Mapping[str, Any] | None = None
    #: The injury signal for the date. Its `ramp_week` must be the build's block week.
    injury_signal: Any = None
    #: The stored athlete constraints, for the constraint report.
    constraints: Sequence[dict] = field(default_factory=list)
    #: The suitability ratings in force, keyed by exercise.
    constraints_ratings: Mapping[str, Any] = field(default_factory=dict)
    #: Every e1RM override row, and every withdrawal row. The build selects the one in force
    #: per lift with `override_in_force`, which is the same rule `queries.e1rm_override` uses.
    e1rm_overrides: Sequence[dict] = field(default_factory=list)
    e1rm_withdrawals: Sequence[dict] = field(default_factory=list)
    #: Declared breaks, which freeze their weeks for the under-MEV reset.
    declared_breaks: Sequence[dict] = field(default_factory=list)
    #: The descriptive acute:chronic exposure report.
    exposure_report: Any = None
    #: Suitability ratings in force on the date, keyed by exercise.
    suitability: Mapping[str, Any] = field(default_factory=dict)
    #: The dwell cycle counter per exercise.
    dwell_counts: Mapping[str, int] = field(default_factory=dict)
    #: The most recent working date per exercise, strictly before the build date.
    last_used: Mapping[str, str] = field(default_factory=dict)
    #: Recent session choices for this session type, newest first.
    choice_history: Any = ()
    #: The exercise actually performed in each slot of the last completed session of this
    #: type, keyed by position in the configured session template gathered here. This is the
    #: performed record, not the frozen plan: a substitution resolves through the set's own
    #: attribution, so the document carries the same exposure the live adapter reads.
    #:
    #: The key is a *configured-template* position, which is not necessarily the position the
    #: resolver's shaped template gives that slot: minimum-session shaping prunes optional
    #: slots and accessory sessions synthesise their own, so a bare position would name the
    #: wrong slot (or none). `template_slot_ids` is the identity that makes the map portable.
    previous_choices: Mapping[int, str] = field(default_factory=dict)
    #: The configured session template's slot ids in order, so a reader can remap
    #: `previous_choices` from configured positions onto a shaped template's positions by
    #: identity instead of trusting an index. Empty when the document gathered no history
    #: (no session type), in which case positions are read as they are.
    template_slot_ids: tuple[str, ...] = ()
    #: The flattened settings registry plus the budget snapshot for the date.
    settings_state: Any = None
    #: Every non-voided session fragment. The budget's weekly reads slice this frame.
    sessions: Any = None
    #: Every clean set. The budget's weekly reads slice this frame.
    clean_sets: Any = None
    #: Volume exemptions recorded across all weeks, as `(start, end)` keyed rows.
    volume_exemptions: Sequence[dict] = field(default_factory=list)
    #: Training days for the schedule's rolling choice.
    training_days: Sequence[dict] = field(default_factory=list)
    #: The most recent non-voided session date strictly before the build date.
    last_session_before: str | None = None
    #: Non-voided session dates up to and including the build date.
    session_dates: Sequence[str] = field(default_factory=list)
    #: The dated context fields. Carried so a build never re-derives them from the store.
    dated: Any = None

    def __post_init__(self) -> None:
        """Freeze every owned container; copy the three frames they cannot freeze."""
        for info in fields(self):
            value = getattr(self, info.name)
            if info.name in _FRAME_FIELDS:
                object.__setattr__(self, info.name, _copy_frame(value))
            else:
                object.__setattr__(self, info.name, _freeze(value))


@dataclass(frozen=True)
class PrescriptionInputs:
    """Everything `build_from_inputs` needs, with no ambient dependencies.

    Build options mirror today's `build_prescription` keyword arguments so the adapter is a
    straight translation and no call site has to change its meaning.

    Construction normalises the nested blocks: `ConfigBundle`, `CatalogueInputs`,
    `ProfileInputs`, `HistoryInputs` and `DerivedInputs` freeze or copy everything they own.
    That is what makes `fingerprint()` describe an immutable build input rather than one that
    a caller can still edit through a retained reference.
    """

    schema_version: str
    for_date: str
    session_type: str

    # Dated state, read at or before `for_date`.
    history: HistoryInputs
    profile: ProfileInputs
    dated: DatedStateInputs

    # Static documents, pre-parsed and immutable.
    config: ConfigBundle
    catalogue: CatalogueInputs
    document: Any  # rules.loader.RuleDocument

    # The dated decisions and reads the build consumes as data.
    derived: DerivedInputs | None = None

    # Derived inputs the caller may precompute and share across builds.
    thresholds: Any = None
    undulation: Any = None
    vbt: Any = None
    template: Any = None

    # Build options.
    apply_selection: bool = False
    selection_confirmed: bool = False
    minimum_session: bool = False
    minimum_target_minutes: int | None = None
    minimum_include_main: bool = False
    minimum_accessories_only: bool = False
    #: The athlete's choice of a recovery session (MOD-ILL-001).
    illness_recovery: bool = False
    technique_throttle: bool = False
    technique_throttle_pattern: str | Sequence[str] | None = None
    # How this build presents the deload decision (issue #125):
    # presentation/issuance/pending owner answer/frozen schedule.
    # The trigger/scope derivation itself is core-owned flag-on
    # and restated flag-off from the same resolved policy; no
    # precomputed decision travels in the document.
    deload_context: Any = None
    drop_confirmed: bool = False
    top_set_intent: str | None = None
    use_resolver: bool | None = None
    apply_drop: bool = True
    projected_items: tuple[Mapping[str, Any], ...] = ()
    projected_sessions: int = 0
    # Flagged Rust prescriber (issue #80): a stored seed a regeneration
    # reuses. None draws entropy (or the UI override) at build time when
    # the Rust resolver is enabled; ignored on the Python paths.
    rust_seed: int | None = None
    # Exact load catalogue (issue #137): only iOS issuance sets
    # this; web/preview/what-if builds leave it off so no
    # catalogue is requested or derived for them. Part of the
    # document digest, so a cached no-catalogue build is never
    # reused for issuance (or vice versa).
    request_load_catalogue: bool = False

    def __post_init__(self) -> None:
        if self.schema_version != SCHEMA_VERSION:
            raise PrescriptionInputsError(
                f"unsupported input schema {self.schema_version!r}; "
                f"this build reads {SCHEMA_VERSION!r}"
            )
        if not self.for_date:
            raise PrescriptionInputsError("for_date is required")
        if not self.session_type:
            raise PrescriptionInputsError("session_type is required")
        object.__setattr__(self, "projected_items", _freeze(self.projected_items))

    def fingerprint(self) -> str:
        """The canonical JSON body of this document.

        Two documents with the same fingerprint describe the same build. This remains the
        canonical JSON representation; `digest()` is the cheaper versioned identity used by
        content caches.
        """
        return canonical_json(self, path="prescription_inputs")

    def digest(self) -> str:
        """The versioned, frame-aware content digest of this document.

        Same document, same digest. It is the key the engine's in-process result cache uses
        with the code version; unlike `fingerprint()` it hashes DataFrames from their schema
        and bulk column values instead of walking every cell through the canonical JSON tree.
        The algorithm is versioned by `canonical.CONTENT_DIGEST_VERSION`.
        """
        return content_digest(self, path="prescription_inputs")

    def to_json(self, *, pretty: bool = False) -> str:
        """Render this document in the saved-document format."""
        from strength_coach.prescribe import document

        return document.dumps(self, pretty=pretty)

    @classmethod
    def from_json(cls, text: str) -> PrescriptionInputs:
        """Parse a saved document, rejecting an unknown format or schema."""
        from strength_coach.prescribe import document

        return document.loads(text)

    def save(self, path: str | Path, *, pretty: bool = False) -> None:
        """Write this document to `path` in the saved-document format."""
        from strength_coach.prescribe import document

        document.write(path, self, pretty=pretty)

    @classmethod
    def load(cls, path: str | Path) -> PrescriptionInputs:
        """Read a saved document from `path`."""
        from strength_coach.prescribe import document

        return document.read(path)


def override_in_force(
    overrides: Sequence[Mapping[str, Any]],
    withdrawals: Sequence[Mapping[str, Any]],
    exercise_id: str,
    on_date: str,
) -> Mapping[str, Any] | None:
    """The e1RM override in force for one lift on one date.

    A pure restatement of the rule in `queries.e1rm_override`: the latest row wins, an expired
    or future-dated row never applies, and a withdrawal effective on or before the date removes
    the override from that date. The comparison is (effective_from, created_at) with the
    withdrawal winning an exact tie, because it is the explicit "no override" record.
    """
    mine = [
        row for row in overrides
        if str(row["exercise_id"]) == str(exercise_id)
        and str(row["effective_from"]) <= str(on_date)
        and (row.get("expires_on") is None or str(row["expires_on"]) >= str(on_date))
    ]
    if not mine:
        return None
    row = max(mine, key=lambda item: (str(item["effective_from"]), int(item["override_id"])))
    latest_withdrawal = max(
        (
            item for item in withdrawals
            if str(item["exercise_id"]) == str(exercise_id)
            and str(item["effective_from"]) <= str(on_date)
        ),
        key=lambda item: (str(item["effective_from"]), int(item["withdrawal_id"])),
        default=None,
    )
    if latest_withdrawal is not None and (
        str(latest_withdrawal["effective_from"]), str(latest_withdrawal["created_at"])
    ) >= (str(row["effective_from"]), str(row["created_at"])):
        return None
    return row


def _to_json_value(value: Any) -> Any:
    """Convert a frozen document into plain JSON-compatible data.

    `MappingProxyType` and `frozenset` are not JSON types, so they are unwrapped here. The
    canonical form in `canonical.py` handles them directly; this is for the readable
    representation a human or a test inspects.
    """
    if isinstance(value, Mapping):
        return {str(key): _to_json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_json_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_to_json_value(item) for item in value), key=repr)
    if is_dataclass(value) and not isinstance(value, type):
        return {
            info.name: _to_json_value(getattr(value, info.name)) for info in fields(value)
        }
    return value


def to_json(inputs: PrescriptionInputs) -> dict[str, Any]:
    """The readable JSON representation of an input document.

    Distinct from `fingerprint()` and `digest()`: this form is for inspection and debugging,
    and is not guaranteed byte-stable. Use `fingerprint()` for the canonical body and
    `digest()` for a content identity.
    """
    return _to_json_value(inputs)

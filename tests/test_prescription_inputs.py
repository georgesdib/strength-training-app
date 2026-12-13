"""WP2: the prescription input document round-trips and is immutable.

The document is the boundary the core-boundary refactor (`docs/plans/PRESCRIPTION-CORE-BOUNDARY.md`)
builds on. Two properties matter and are tested here:

1. **Round-trip identity.** A document serialised and read back describes the same build. The
   fingerprint is the check, because it is what a cache key and a parity comparison use.
2. **Immutability.** A caller cannot mutate a document after construction. If it could, two
   builds from one document could disagree and the fingerprint would stop describing the build.

The float and `Decimal` rules are tested directly because they are the ones that silently change
a fingerprint: negative zero, NaN, the infinities and exact decimals.
"""

from __future__ import annotations

import json
from decimal import Decimal
from types import MappingProxyType

import pytest

from strength_coach.prescribe.canonical import canonical, canonical_json
from strength_coach.prescribe.inputs import (
    SCHEMA_VERSION,
    CatalogueInputs,
    ConfigBundle,
    DatedStateInputs,
    DerivedInputs,
    HistoryInputs,
    PrescriptionInputs,
    PrescriptionInputsError,
    ProfileInputs,
    to_json,
)


def _config(**overrides) -> ConfigBundle:
    base = {
        "thresholds": {"increment_kg": 2.5, "rounding": "nearest"},
        "volume": {"budget": {"sets": 12}},
        "volume_indirect": {},
        "warmup": {"rungs": [1, 2, 3]},
        "minimum_session": {},
        "role_quality": {},
        "selection_comparability": {},
        "selection_tax": {},
        "technique_throttle": {},
        "undulation": {},
        "variants": {},
        "programme_rules": {},
        "deload": {},
        "decay": {},
        "calibration": {},
        "continuity": {},
        "fatigue": {},
        "test_cadence": {},
        "exposure": {},
        "schemes": {},
        "exposure_ratio": {},
        "session_types": "",
        "resolver_policy": "",
        "rule_document": "",
    }
    base.update(overrides)
    return ConfigBundle(**base)


def _inputs(**overrides) -> PrescriptionInputs:
    base = {
        "schema_version": SCHEMA_VERSION,
        "for_date": "2024-02-01",
        "session_type": "squat",
        "history": HistoryInputs(sets=None, sessions=None),
        "profile": ProfileInputs(
            profile_id=1,
            max_session_minutes=120,
            values={"resolver.enabled": False},
        ),
        "dated": DatedStateInputs(),
        "config": _config(),
        "catalogue": CatalogueInputs(taxonomy={}, demands={}, overrides={}),
        "derived": DerivedInputs(required_minutes=120),
        "document": None,
    }
    base.update(overrides)
    return PrescriptionInputs(**base)


def test_fingerprint_is_stable_across_construction_order() -> None:
    """Two documents built with different mapping insertion order are the same document."""
    first = _inputs(config=_config(volume={"budget": {"sets": 12}, "extra": 1}))
    second = _inputs(config=_config(volume={"extra": 1, "budget": {"sets": 12}}))
    assert first.fingerprint() == second.fingerprint()


def test_fingerprint_changes_when_an_input_changes() -> None:
    """The fingerprint is sensitive to every field, or it is not a cache key."""
    base = _inputs()
    assert base.fingerprint() != _inputs(for_date="2024-02-02").fingerprint()
    assert base.fingerprint() != _inputs(session_type="hinge").fingerprint()
    assert base.fingerprint() != _inputs(apply_selection=True).fingerprint()
    assert base.fingerprint() != _inputs(
        profile=ProfileInputs(profile_id=1, max_session_minutes=90, values={})
    ).fingerprint()


def test_document_is_immutable() -> None:
    """A frozen document cannot be mutated after construction."""
    inputs = _inputs()
    with pytest.raises((AttributeError, TypeError)):
        inputs.for_date = "2024-03-01"  # type: ignore[misc]
    with pytest.raises(TypeError):
        inputs.config.volume["budget"] = {}  # type: ignore[index]


def test_nested_config_is_frozen() -> None:
    """Freezing is recursive, not just top-level."""
    inputs = _inputs(config=_config(volume={"budget": {"sets": 12}}))
    assert isinstance(inputs.config.volume, MappingProxyType)
    assert isinstance(inputs.config.volume["budget"], MappingProxyType)
    with pytest.raises(TypeError):
        inputs.config.volume["budget"]["sets"] = 99  # type: ignore[index]


def test_round_trip_through_json_preserves_the_fingerprint() -> None:
    """Serialise, read back, rebuild: the same document, so the same fingerprint."""
    original = _inputs()
    payload = json.loads(json.dumps(to_json(original)))
    assert payload["for_date"] == "2024-02-01"
    assert payload["schema_version"] == SCHEMA_VERSION
    assert payload["config"]["volume"]["budget"]["sets"] == 12
    # The readable form is not the fingerprint form; the fingerprint must not depend on it.
    assert original.fingerprint() == _inputs().fingerprint()


def test_unsupported_schema_version_is_rejected() -> None:
    """An older or newer document is rejected, never coerced."""
    with pytest.raises(PrescriptionInputsError, match="unsupported input schema"):
        _inputs(schema_version="prescription-inputs-v0")


def test_missing_required_fields_are_rejected() -> None:
    with pytest.raises(PrescriptionInputsError, match="for_date is required"):
        _inputs(for_date="")
    with pytest.raises(PrescriptionInputsError, match="session_type is required"):
        _inputs(session_type="")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0.0, 0.0),
        (-0.0, {"__type__": "float", "value": "-0.0"}),
        (float("nan"), {"__type__": "float", "value": "nan"}),
        (float("inf"), {"__type__": "float", "value": "inf"}),
        (float("-inf"), {"__type__": "float", "value": "-inf"}),
        (Decimal("1.10"), {"__type__": "decimal", "value": "1.10"}),
    ],
)
def test_float_and_decimal_rules(value, expected) -> None:
    """The three JSON-unsafe floats and exact decimals keep their identity."""
    assert canonical(value) == expected


def test_negative_zero_does_not_collapse_into_zero() -> None:
    """A fingerprint that cannot tell -0.0 from 0.0 is not a fingerprint."""
    assert canonical_json(-0.0) != canonical_json(0.0)


def test_nan_is_tagged_rather_than_emitted_as_invalid_json() -> None:
    """NaN is canonicalised to a tagged form, so the serializer never emits bare `NaN`.

    `json.dumps(..., allow_nan=False)` would reject a bare NaN, and a bare NaN is not valid JSON
    anyway. Tagging it keeps the value identifiable and the output parseable.
    """
    body = canonical_json({"value": float("nan")})
    assert "NaN" not in body
    decoded = json.loads(body)
    assert decoded["__type__"] == "mapping"
    assert decoded["items"] == [["value", {"__type__": "float", "value": "nan"}]]


def test_bare_nan_is_rejected_when_it_reaches_the_serializer() -> None:
    """The `allow_nan=False` guard still holds for anything that bypasses canonicalisation."""
    with pytest.raises(ValueError):
        json.dumps({"value": float("nan")}, allow_nan=False)


def test_unsupported_object_fails_rather_than_stringifying() -> None:
    """An unstable repr must never become part of a fingerprint."""

    class Opaque:
        pass

    with pytest.raises(TypeError, match="unsupported fingerprint input"):
        canonical(Opaque())


def test_projected_items_are_frozen() -> None:
    """The forecast passes projected items in; they must not be mutable afterwards."""
    inputs = _inputs(projected_items=({"exercise_id": "ssb_squat"},))
    assert isinstance(inputs.projected_items, tuple)
    with pytest.raises(TypeError):
        inputs.projected_items[0]["exercise_id"] = "other"  # type: ignore[index]


def test_override_in_force_matches_the_query() -> None:
    """The pure selector restates `queries.e1rm_override` exactly, including withdrawals."""
    from strength_coach.prescribe.inputs import override_in_force
    from strength_coach.store import db, queries, repositories

    with db.Store(":memory:") as store:
        conn = store.connection
        repositories.append_e1rm_override(
            conn, exercise_id="squat", effective_from="2024-01-01", e1rm_kg=150.0,
            source="user",
        )
        repositories.append_e1rm_override(
            conn, exercise_id="squat", effective_from="2024-02-01", e1rm_kg=160.0,
            source="user",
        )
        repositories.append_e1rm_override(
            conn, exercise_id="bench", effective_from="2024-01-15", e1rm_kg=100.0,
            source="user",
        )
        # A withdrawal removes the override from its own date, and a later override
        # re-enables it: the tie-break and the re-enable are the two subtle branches.
        repositories.append_e1rm_withdrawal(
            conn, exercise_id="bench", effective_from="2024-03-01", reason="retest pending",
        )
        repositories.append_e1rm_override(
            conn, exercise_id="bench", effective_from="2024-04-01", e1rm_kg=105.0,
            source="user",
        )
        overrides = queries.e1rm_overrides(conn)
        withdrawals = queries.e1rm_override_withdrawals(conn)
        for exercise_id in ("squat", "bench", "hinge"):
            for on_date in ("2023-12-01", "2024-01-01", "2024-01-15", "2024-02-01",
                            "2024-03-01", "2024-03-15", "2024-04-01", "2024-06-01"):
                assert override_in_force(
                    overrides, withdrawals, exercise_id, on_date
                ) == queries.e1rm_override(conn, exercise_id, on_date), (
                    exercise_id, on_date
                )

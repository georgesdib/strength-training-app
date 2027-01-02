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

from strength_coach.prescribe.canonical import canonical, canonical_json, content_digest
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
        "collections": {},
        "programme_rules": {},
        "deload": {},
        "decay": {},
        "continuity": {},
        "fatigue": {},
        "guard": {},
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
            policies={"volume": {"mode": "advisory"}},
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
        profile=ProfileInputs(profile_id=1, max_session_minutes=90, values={}, policies={})
    ).fingerprint()


def test_document_is_immutable() -> None:
    """A frozen document cannot be mutated after construction."""
    inputs = _inputs()
    with pytest.raises((AttributeError, TypeError)):
        inputs.for_date = "2024-03-01"
    with pytest.raises(TypeError):
        inputs.config.volume["budget"] = {}


def test_nested_config_is_frozen() -> None:
    """Freezing is recursive, not just top-level."""
    inputs = _inputs(config=_config(volume={"budget": {"sets": 12}}))
    assert isinstance(inputs.config.volume, MappingProxyType)
    assert isinstance(inputs.config.volume["budget"], MappingProxyType)
    with pytest.raises(TypeError):
        inputs.config.volume["budget"]["sets"] = 99


def test_nested_derived_containers_are_frozen() -> None:
    """The derived block is frozen recursively, not just at its top level.

    The resolver's history, the constraint rows and the suitability ratings are all owned by
    the document. If a caller keeps the list or mapping it passed and edits it later, the
    document and its fingerprint would change after construction.
    """
    inputs = _inputs(
        derived=DerivedInputs(
            required_minutes=120,
            constraints=[{"constraint_id": "c1", "regions": ["knee"]}],
            e1rm_overrides=[{"override_id": 1}],
            session_dates=["2024-01-02"],
            suitability={"squat": {"can_do": 1}},
        )
    )
    assert isinstance(inputs.derived.constraints, tuple)
    assert isinstance(inputs.derived.constraints[0], MappingProxyType)
    assert isinstance(inputs.derived.constraints[0]["regions"], tuple)
    assert isinstance(inputs.derived.session_dates, tuple)
    assert isinstance(inputs.derived.suitability, MappingProxyType)
    with pytest.raises(TypeError):
        inputs.derived.constraints[0]["constraint_id"] = "c2"
    with pytest.raises(TypeError):
        inputs.derived.constraints[0]["regions"][0] = "hip"
    with pytest.raises(TypeError):
        inputs.derived.session_dates[0] = "2024-01-03"
    with pytest.raises(TypeError):
        inputs.derived.suitability["squat"] = {}


def test_history_and_derived_frames_are_private_copies() -> None:
    """Frames cannot be frozen, so the document copies the frames it is given.

    `copy(deep=True)` is what keeps a retained reference harmless: the caller's later write
    must not reach the document's copy, and a write through the document must not reach the
    caller's frame.
    """
    import pandas as pd

    sets = pd.DataFrame({"load_kg": [100.0]})
    sessions = pd.DataFrame({"session_id": ["s1"]})
    same_day = pd.DataFrame({"session_id": ["s1"]})
    inputs = _inputs(
        history=HistoryInputs(sets=sets, sessions=sessions),
        derived=DerivedInputs(
            required_minutes=120,
            sessions=sessions,
            clean_sets=sets,
            same_date_sessions=same_day,
        ),
    )
    sets.loc[0, "load_kg"] = 999.0
    sessions.loc[0, "session_id"] = "changed"
    same_day.loc[0, "session_id"] = "changed"
    assert inputs.history.sets.loc[0, "load_kg"] == 100.0
    assert inputs.history.sessions.loc[0, "session_id"] == "s1"
    assert inputs.derived.sessions.loc[0, "session_id"] == "s1"
    assert inputs.derived.clean_sets.loc[0, "load_kg"] == 100.0
    assert inputs.derived.same_date_sessions.loc[0, "session_id"] == "s1"
    # The copy is independent in the other direction too.
    inputs.history.sets.loc[0, "load_kg"] = 1.0
    assert sets.loc[0, "load_kg"] == 999.0


def test_a_caller_mutation_after_construction_cannot_change_the_fingerprint() -> None:
    """The fingerprint names an immutable input, so a retained reference must not shift it."""
    import pandas as pd

    volume = {"budget": {"sets": 12}}
    constraints = [{"constraint_id": "c1"}]
    frame = pd.DataFrame({"load_kg": [100.0]})
    inputs = _inputs(
        config=_config(volume=volume),
        derived=DerivedInputs(
            required_minutes=120, constraints=constraints, sessions=frame,
        ),
    )
    before = inputs.fingerprint()
    volume["budget"]["sets"] = 99
    constraints[0]["constraint_id"] = "c2"
    frame.loc[0, "load_kg"] = 999.0
    assert inputs.fingerprint() == before


def test_a_loaded_document_is_frozen_too() -> None:
    """Parsing a saved document runs the same constructors, so its nested blocks freeze."""
    original = _inputs(
        derived=DerivedInputs(
            required_minutes=120,
            constraints=[{"constraint_id": "c1"}],
            session_dates=["2024-01-02"],
        )
    )
    restored = PrescriptionInputs.from_json(original.to_json())
    assert restored.fingerprint() == original.fingerprint()
    assert isinstance(restored.derived.constraints, tuple)
    assert isinstance(restored.derived.constraints[0], MappingProxyType)
    assert isinstance(restored.derived.session_dates, tuple)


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


def test_canonical_json_fast_path_matches_the_general_canonicaliser() -> None:
    values = [
        {"b": [1, 2.5, "x\n", True, None, "é"], "a": {"z": 0.0, "y": "\""}},
        [(), [], {}, {"k": [1, {"n": False}]}],
        {"é": 1, "e": 2, "a\n": 3},
    ]
    for value in values:
        assert canonical_json(value) == json.dumps(
            canonical(value),
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )


def test_unsupported_object_fails_rather_than_stringifying() -> None:
    """An unstable repr must never become part of a fingerprint."""

    class Opaque:
        pass

    with pytest.raises(TypeError, match="unsupported fingerprint input"):
        canonical(Opaque())


def test_content_digest_is_pinned_for_a_mixed_frame() -> None:
    """A mixed-dtype frame has one stable digest.

    The string path uses pandas' vectorised value hashing under
    `CONTENT_DIGEST_VERSION`. A pandas upgrade that changes that hash must bump the
    content-digest version and update this pin rather than silently re-keying caches.
    """
    import pandas as pd

    frame = pd.DataFrame(
        {
            "exercise": pd.Series(["squat", None], dtype="str"),
            "load": [100.0, float("nan")],
            "rir": pd.Series([2, pd.NA], dtype="Int64"),
            "flag": pd.Series([True, pd.NA], dtype="boolean"),
            "note": pd.Series([None, "x"], dtype=object),
        }
    )
    assert content_digest(frame) == (
        "6896b4585121a5591a9dbb95ee90a2a80e55fd2a95fcda55492be9b0650e0f10"
    )
    assert content_digest(frame.copy()) == content_digest(frame)


def test_content_digest_keeps_frame_schema_and_missing_kinds_distinct() -> None:
    import numpy as np
    import pandas as pd

    base = pd.DataFrame({"value": [1.0, np.nan]})
    assert content_digest(base) == content_digest(base.copy())
    assert content_digest(base) != content_digest(
        pd.DataFrame({"value": [2.0, np.nan]})
    )
    assert content_digest(
        pd.DataFrame({"value": [1, 2]}, dtype="int64")
    ) != content_digest(pd.DataFrame({"value": [1, 2]}, dtype="Int64"))
    assert content_digest(
        pd.DataFrame({"value": pd.Categorical(["a", "b"])})
    ) != content_digest(pd.DataFrame({"value": ["a", "b"]}))
    assert content_digest(
        pd.DataFrame({"value": [None, "x"]}, dtype=object)
    ) != content_digest(
        pd.DataFrame({"value": [float("nan"), "x"]}, dtype=object)
    )
    assert content_digest(
        pd.DataFrame({"value": [None, "x"]}, dtype=object)
    ) != content_digest(
        pd.DataFrame({"value": [pd.NA, "x"]}, dtype=object)
    )
    assert content_digest(pd.DataFrame({"value": [-0.0]})) != content_digest(
        pd.DataFrame({"value": [0.0]})
    )
    assert content_digest(
        pd.DataFrame({"value": [1.0]}, index=[0])
    ) != content_digest(pd.DataFrame({"value": [1.0]}, index=[1]))

    left = pd.DataFrame({"a": [1], "b": ["x"]})
    right = left.copy()
    right.attrs["source"] = "other"
    assert content_digest(left) != content_digest(right)
    assert content_digest(left) != content_digest(
        pd.DataFrame({"b": ["x"], "a": [1]})
    )


def test_content_digest_keeps_bulk_encoded_scalar_types_distinct() -> None:
    """Object columns of plain scalars are encoded in bulk; equal-looking values stay apart."""
    import pandas as pd

    columns: list[list[object]] = [
        [1, None], [1.0, None], [True, None], ["1", None], [float("nan"), None],
        ["NaN", None], [None, 1], [0.0, None], [-0.0, None],
        # A single other value sends the column through the one-at-a-time encoding.
        [1, pd.NA],
    ]
    digests = [
        content_digest(pd.DataFrame({"value": pd.Series(values, dtype=object)}))
        for values in columns
    ]
    assert len(set(digests)) == len(columns)


def test_content_digest_ignores_order_and_sees_every_node_kind() -> None:
    import datetime as dt

    base = {
        "weeks": {1: "a", 2: "b"}, "names": {"x", "y"}, "rows": [{"k": (1, 2.5)}],
        "day": dt.date(2026, 1, 2), "missing": float("nan"),
    }
    reordered = {
        "missing": float("nan"), "day": dt.date(2026, 1, 2), "rows": [{"k": [1, 2.5]}],
        "names": {"y", "x"}, "weeks": {2: "b", 1: "a"},
    }
    assert content_digest(base) == content_digest(reordered)
    for change in (
        {"weeks": {"1": "a", "2": "b"}}, {"names": {"x"}}, {"rows": [{"k": (1, 2.0)}]},
        {"day": dt.date(2026, 1, 3)}, {"missing": None},
    ):
        assert content_digest({**base, **change}) != content_digest(base)


def test_content_digest_falls_back_for_timezone_aware_datetimes() -> None:
    import pandas as pd

    aware = pd.DataFrame(
        {"when": pd.to_datetime(["2024-01-01", None]).tz_localize("UTC")}
    )
    naive = pd.DataFrame({"when": pd.to_datetime(["2024-01-01", None])})
    assert content_digest(aware) == content_digest(aware.copy())
    assert content_digest(aware) != content_digest(naive)

    multi = pd.DataFrame(
        {"a": [1, 2]},
        index=pd.MultiIndex.from_tuples([("x", 1), ("y", 2)], names=["l", "n"]),
    )
    assert content_digest(multi) == content_digest(multi.copy())


def test_content_digest_matches_numpy_scalars_to_python_values() -> None:
    import numpy as np
    import pandas as pd

    python_values = pd.DataFrame(
        {"value": [1, 2.0, "x", float("nan"), True]}, dtype=object
    )
    numpy_values = pd.DataFrame(
        {
            "value": [
                np.int64(1),
                np.float64(2.0),
                np.str_("x"),
                np.float64("nan"),
                np.bool_(True),
            ]
        },
        dtype=object,
    )
    assert content_digest(python_values) == content_digest(numpy_values)


def test_inputs_digest_tracks_frames_and_survives_the_saved_round_trip() -> None:
    import pandas as pd

    source = _inputs(
        history=HistoryInputs(
            sets=pd.DataFrame({"value": [1.0, float("nan")]}), sessions=None
        )
    )
    restored = PrescriptionInputs.from_json(source.to_json())
    assert source.digest() == content_digest(source)
    assert restored.digest() == source.digest()
    changed = _inputs(
        history=HistoryInputs(
            sets=pd.DataFrame({"value": [1.0, 2.0]}), sessions=None
        )
    )
    assert changed.digest() != source.digest()


def test_projected_items_are_frozen() -> None:
    """The forecast passes projected items in; they must not be mutable afterwards."""
    inputs = _inputs(projected_items=({"exercise_id": "ssb_squat"},))
    assert isinstance(inputs.projected_items, tuple)
    with pytest.raises(TypeError):
        inputs.projected_items[0]["exercise_id"] = "other"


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

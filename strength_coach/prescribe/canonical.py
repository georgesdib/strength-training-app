"""Deterministic canonicalisation of build inputs.

Extracted from `prescribe/resolver.py` so the fingerprint and the core-boundary input document
share one serializer. Two serializers would drift, and a drifted serializer changes a
prescription fingerprint without changing a prescription.

The rules here are load-bearing, not cosmetic:

- Floats are emitted as-is except for the three cases JSON cannot round-trip: NaN, the infinities
  and negative zero. `json.dumps(..., allow_nan=False)` rejects the first two outright, and
  negative zero would otherwise collapse into `0.0` and change a fingerprint.
- `Decimal` becomes a tagged string, because a JSON number would lose the exact value.
- Mappings and sets are sorted by their canonical JSON form, so two equal mappings built in a
  different insertion order produce the same bytes.
- Unsupported objects raise rather than falling back to `repr`, which is not stable across runs
  or machines.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import struct
from collections.abc import Callable, Mapping
from dataclasses import fields, is_dataclass
from decimal import Decimal
from json.encoder import encode_basestring_ascii
from pathlib import PurePath
from types import MappingProxyType
from typing import Any, cast

import numpy as np
import pandas as pd
from pandas.util import hash_pandas_object

CONTENT_DIGEST_VERSION = "prescription-content-v2"

#: Exact types checked before the slower `Mapping` ABC test; documents are built from these.
_MAPPING_TYPES = (dict, MappingProxyType)

#: Object-column values the C encoder writes unambiguously: `None`, booleans, integers, floats
#: (including `NaN`) and strings each have a distinct JSON form.
_JSON_SCALARS = frozenset({type(None), bool, int, float, str})


class _CanonicalFastPathMiss(Exception):
    """The value needs the general canonicaliser (not a plain JSON-like tree)."""


def _plain_canonical_json(
    value: Any, other: Callable[[Any], str] | None = None,
) -> str:
    """Canonical JSON for the plain JSON-like subset of `canonical`.

    Byte-identical to `canonical_json`'s general `canonical()` + `json.dumps`
    path for None, exact bool/int/str, finite floats other than negative zero,
    mappings with exact string keys, and lists/tuples. Anything else raises
    `_CanonicalFastPathMiss` so the caller runs the general path unchanged,
    unless `other` is given: it then encodes that one node, and the rest of
    the tree stays on this path.
    """
    value_type = type(value)
    if value is None:
        return "null"
    if value_type is bool:
        return "true" if value else "false"
    if value_type is str:
        return encode_basestring_ascii(value)
    if value_type is int:
        return str(value)
    if value_type is float:
        if not math.isfinite(value) or (
            value == 0.0 and math.copysign(1.0, value) < 0.0
        ):
            if other is not None:
                return other(value)
            raise _CanonicalFastPathMiss
        return repr(value)
    if value_type in _MAPPING_TYPES or isinstance(value, Mapping):
        keyed: list[tuple[str, Any]] = []
        for key, item in value.items():
            if type(key) is not str:
                if other is not None:
                    return other(value)
                raise _CanonicalFastPathMiss
            keyed.append((encode_basestring_ascii(key), item))
        keyed.sort(key=lambda entry: entry[0])
        body = ",".join(
            "[" + key_text + "," + _plain_canonical_json(item, other) + "]"
            for key_text, item in keyed
        )
        return '{"__type__":"mapping","items":[' + body + "]}"
    if value_type in (list, tuple):
        body = ",".join([_plain_canonical_json(item, other) for item in value])
        return '{"__type__":"sequence","items":[' + body + "]}"
    if other is not None:
        return other(value)
    raise _CanonicalFastPathMiss


class _UnsupportedFrame(NotImplementedError):
    """A frame dtype or shape the fast digest does not handle; use the canonical frame path."""


def dtype_info(dtype) -> dict:
    """Describe a pandas dtype structurally, including ordered categoricals."""
    info: dict[str, object] = {
        "type": f"{type(dtype).__module__}.{type(dtype).__qualname__}",
        "str": str(dtype),
    }
    if hasattr(dtype, "categories"):
        info["categories"] = canonical(list(dtype.categories), path="dtype.categories")
        info["ordered"] = bool(getattr(dtype, "ordered", False))
    return info


def canonical(value: Any, *, path: str = "input"):
    """Deterministically canonicalise supported build inputs.

    Unsupported objects fail rather than being stringified with an unstable repr. Dataframes and
    known dataclasses are represented structurally; mappings are sorted by canonical key.
    """
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if math.isnan(value):
            return {"__type__": "float", "value": "nan"}
        if math.isinf(value):
            return {
                "__type__": "float",
                "value": "inf" if value > 0 else "-inf",
            }
        if value == 0:
            return (
                {"__type__": "float", "value": "-0.0"}
                if math.copysign(1.0, value) < 0
                else 0.0
            )
        return value
    if isinstance(value, Decimal):
        return {"__type__": "decimal", "value": str(value)}
    if isinstance(value, PurePath):
        return {"__type__": "path", "name": value.name}
    if isinstance(value, (dt.date, dt.datetime)):
        return {"__type__": type(value).__name__, "value": value.isoformat()}
    if isinstance(value, bytes):
        return {"__type__": "bytes", "hex": value.hex()}
    if isinstance(value, Mapping):
        items = [
            [canonical(key, path=f"{path}.key"), canonical(item, path=f"{path}.{key}")]
            for key, item in value.items()
        ]
        items.sort(key=lambda pair: json.dumps(pair[0], sort_keys=True))
        return {"__type__": "mapping", "items": items}
    if isinstance(value, (list, tuple)):
        return {
            "__type__": "sequence",
            "items": [
                canonical(item, path=f"{path}[{index}]")
                for index, item in enumerate(value)
            ],
        }
    if isinstance(value, (set, frozenset)):
        items = [canonical(item, path=f"{path}[]") for item in value]
        items.sort(key=lambda item: json.dumps(item, sort_keys=True))
        return {"__type__": "set", "items": items}
    module = type(value).__module__
    if module.startswith("pandas") and type(value).__name__ in {"NAType", "NaTType"}:
        return {"__type__": "pandas_missing", "name": type(value).__name__}
    if module.startswith("pandas") and type(value).__name__ == "DataFrame":
        return {
            "__type__": "dataframe",
            "columns": [
                {
                    "name": canonical(column, path=f"{path}.columns[{index}]"),
                    "dtype": dtype_info(value.columns.dtype),
                }
                for index, column in enumerate(value.columns)
            ],
            "column_names": canonical(
                list(value.columns.names), path=f"{path}.column_names"
            ),
            "index": {
                "type": f"{type(value.index).__module__}.{type(value.index).__qualname__}",
                "dtype": dtype_info(value.index.dtype),
                "names": canonical(list(value.index.names), path=f"{path}.index.names"),
                "values": canonical(list(value.index), path=f"{path}.index.values"),
            },
            "dtypes": [dtype_info(dtype) for dtype in value.dtypes],
            "data": canonical(value.to_numpy().tolist(), path=f"{path}.data"),
            "attrs": canonical(value.attrs, path=f"{path}.attrs"),
        }
    if is_dataclass(value) and not isinstance(value, type):
        return {
            "__type__": f"{type(value).__module__}.{type(value).__qualname__}",
            "fields": {
                field.name: canonical(
                    getattr(value, field.name), path=f"{path}.{field.name}"
                )
                for field in fields(value)
            },
        }
    if module.startswith("numpy") and hasattr(value, "item"):
        return canonical(cast(Any, value).item(), path=path)
    raise TypeError(f"{path}: unsupported fingerprint input {type(value).__name__}")


def canonical_json(value: Any, *, path: str = "input") -> str:
    """The canonical JSON body used for fingerprints and input hashes.

    `sort_keys` and the compact separators are part of the contract: a fingerprint computed with
    different separators is a different fingerprint for the same input. Plain JSON-like trees
    use a direct encoder that emits the same bytes; any other value runs the general
    `canonical` path.
    """
    try:
        return _plain_canonical_json(value)
    except _CanonicalFastPathMiss:
        return json.dumps(
            canonical(value, path=path),
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )


def canonical_digest(value: Any, *, path: str = "input") -> str:
    """SHA-256 digest of one component's canonical JSON body.

    A fingerprint can compose component digests instead of embedding and re-canonicalising
    the full document-sized trees a second time. The digest covers exactly the same bytes
    `canonical_json` produces, so the value is as reproducible as the canonical form itself.
    """
    return hashlib.sha256(canonical_json(value, path=path).encode("utf-8")).hexdigest()


def content_digest(value: Any, *, path: str = "input") -> str:
    """Versioned content digest for build inputs, with fast DataFrame hashing.

    The non-frame structure keeps the canonical type tags, mapping ordering and leaf encoding.
    A DataFrame is reduced to a digest of its schema, index and column payloads instead of a
    per-cell Python walk. Inputs outside the supported DataFrame dtypes fall back to the
    canonical JSON frame digest, so an exotic frame is slower but never mis-hashed.

    Unlike `canonical_digest`, this is not a digest of the canonical JSON body. It is a
    versioned content identity and its algorithm may change with CONTENT_DIGEST_VERSION.
    """
    body = (
        '{"value":' + _content_json(value, path=path)
        + ',"version":' + encode_basestring_ascii(CONTENT_DIGEST_VERSION) + "}"
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _content_json(value: Any, *, path: str) -> str:
    """Canonical JSON in which a DataFrame is replaced by its content digest.

    Plain nodes are written directly. Only the nodes that encoder cannot describe (frames,
    dataclasses, sets, non-string keys, dates, tagged floats) are handled one by one here, so a
    single such leaf no longer puts the whole document on the slow path.
    """
    def encode(item: Any) -> str:
        return _plain_canonical_json(item, special)

    def special(item: Any) -> str:
        if isinstance(item, pd.DataFrame):
            return (
                '{"__type__":"dataframe_digest","digest":"'
                + _frame_content_digest(item, path=path) + '"}'
            )
        if isinstance(item, Mapping):
            pairs = sorted(
                ((encode(key), encode(entry)) for key, entry in item.items()),
                key=lambda pair: pair[0],
            )
            body = ",".join("[" + key + "," + entry + "]" for key, entry in pairs)
            return '{"__type__":"mapping","items":[' + body + "]}"
        if isinstance(item, (list, tuple)):
            return (
                '{"__type__":"sequence","items":['
                + ",".join([encode(entry) for entry in item]) + "]}"
            )
        if isinstance(item, (set, frozenset)):
            return (
                '{"__type__":"set","items":['
                + ",".join(sorted(encode(entry) for entry in item)) + "]}"
            )
        if is_dataclass(item) and not isinstance(item, type):
            name = f"{type(item).__module__}.{type(item).__qualname__}"
            body = ",".join(
                encode_basestring_ascii(field) + ":" + encode(getattr(item, field))
                for field in sorted(entry.name for entry in fields(item))
            )
            return (
                '{"__type__":' + encode_basestring_ascii(name) + ',"fields":{' + body + "}}"
            )
        return json.dumps(
            canonical(item, path=path), sort_keys=True, separators=(",", ":"), allow_nan=False
        )

    return encode(value)


def _frame_content_digest(frame: pd.DataFrame, *, path: str) -> str:
    """Hash one DataFrame from its schema and bulk column values."""
    try:
        metadata = {
            "columns": [
                canonical(column, path=f"{path}.columns[{index}]")
                for index, column in enumerate(frame.columns)
            ],
            "column_names": canonical(list(frame.columns.names), path=f"{path}.column_names"),
            "columns_dtype": dtype_info(frame.columns.dtype),
            "index_type": f"{type(frame.index).__module__}.{type(frame.index).__qualname__}",
            "index_dtype": dtype_info(frame.index.dtype),
            "index_names": canonical(list(frame.index.names), path=f"{path}.index.names"),
            "dtypes": [dtype_info(dtype) for dtype in frame.dtypes],
            "attrs": canonical(frame.attrs, path=f"{path}.attrs"),
            "shape": list(frame.shape),
        }
        try:
            index_series = pd.Series(frame.index)
        except (NotImplementedError, TypeError, ValueError) as exc:
            raise _UnsupportedFrame(f"{path}: index type uses the canonical path") from exc
        index = _series_digest(index_series, path=f"{path}.index")
        columns = [
            _series_digest(frame.iloc[:, position], path=f"{path}.{label}")
            for position, label in enumerate(frame.columns)
        ]
    except _UnsupportedFrame:
        body = canonical_json(frame, path=path).encode("utf-8")
        return hashlib.sha256(b"canonical-frame\0" + body).hexdigest()
    body = json.dumps(
        {"metadata": metadata, "index": index, "columns": columns},
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _series_digest(series: pd.Series, *, path: str) -> str:
    """Hash one Series's values and missing-value mask."""
    dtype = series.dtype
    if pd.api.types.is_object_dtype(dtype):
        return _object_values_digest(series.tolist(), path=path)
    if isinstance(dtype, pd.CategoricalDtype):
        cat = getattr(series, "cat", None)
        if cat is None:
            raise _UnsupportedFrame(f"{path}: categorical values have no codes")
        codes = np.asarray(cat.codes, dtype="<i8")
        return _payload_digest(codes.tobytes())
    if isinstance(dtype, pd.StringDtype):
        return _string_values_digest(series, path=path)
    if isinstance(dtype, pd.DatetimeTZDtype):
        raise _UnsupportedFrame(f"{path}: timezone-aware datetimes use the canonical path")
    extension = isinstance(dtype, pd.api.extensions.ExtensionDtype)
    if pd.api.types.is_bool_dtype(dtype):
        mask = np.asarray(series.isna(), dtype=bool)
        values = (
            series.to_numpy(dtype=bool, na_value=False)
            if extension
            else series.to_numpy(dtype=bool)
        )
        return _payload_digest(np.asarray(values, dtype=np.bool_).tobytes(), mask)
    if pd.api.types.is_integer_dtype(dtype):
        mask = np.asarray(series.isna(), dtype=bool)
        if extension:
            target = getattr(dtype, "numpy_dtype", None)
            if target is None:
                raise _UnsupportedFrame(f"{path}: integer dtype has no numpy target")
            values = series.to_numpy(dtype=target, na_value=0)
        else:
            values = series.to_numpy()
        return _payload_digest(_little_endian(values).tobytes(), mask)
    if pd.api.types.is_float_dtype(dtype):
        mask = np.asarray(series.isna(), dtype=bool)
        if extension:
            values = series.to_numpy(dtype="float64", na_value=0.0)
        else:
            values = np.asarray(series.to_numpy(), dtype="float64")
            values = np.where(mask, 0.0, values)
        payload = np.ascontiguousarray(values, dtype="<f8").tobytes()
        return _payload_digest(payload, mask)
    if pd.api.types.is_datetime64_any_dtype(dtype):
        mask = np.asarray(series.isna(), dtype=bool)
        values = np.asarray(series.to_numpy(), dtype="datetime64[ns]")
        payload = values.view("<i8").copy()
        payload[mask] = 0
        return _payload_digest(payload.tobytes(), mask)
    raise _UnsupportedFrame(f"{path}: dtype {dtype!r} uses the canonical path")


def _payload_digest(payload: bytes, mask: np.ndarray | None = None) -> str:
    """SHA-256 of a length-framed value payload and its optional missing-value mask."""
    digest = hashlib.sha256()
    digest.update(struct.pack("<Q", len(payload)))
    digest.update(payload)
    if mask is not None:
        mask_bytes = np.ascontiguousarray(mask, dtype=np.bool_).tobytes()
        digest.update(struct.pack("<Q", len(mask_bytes)))
        digest.update(mask_bytes)
    return digest.hexdigest()


def _string_values_digest(series: pd.Series, *, path: str) -> str:
    """Hash a pandas string column, preserving positions of missing values."""
    mask = np.asarray(series.isna(), dtype=bool)
    hashes = cast(Any, hash_pandas_object)(series, index=False).to_numpy(dtype="<u8")
    return _payload_digest(hashes.tobytes(), mask)


def _object_values_digest(values: list[Any], *, path: str) -> str:
    """Hash an object column, in bulk when it holds only plain scalars.

    Any other value (`pd.NA`, `NaT`, bytes, dates) sends the column through the type-tagged leaf
    encoding one value at a time.
    """
    values = [value.item() if isinstance(value, np.generic) else value for value in values]
    if _JSON_SCALARS.issuperset(map(type, values)):
        return hashlib.sha256(b"json\0" + json.dumps(values).encode("ascii")).hexdigest()
    digest = hashlib.sha256()
    for index, value in enumerate(values):
        payload = _object_value_payload(value, path=f"{path}[{index}]")
        digest.update(struct.pack("<Q", len(payload)))
        digest.update(payload)
    return digest.hexdigest()


def _object_value_payload(value: Any, *, path: str) -> bytes:
    """A type-tagged byte encoding for one object-column value.

    The tags keep the missing-value kinds distinct (`None`, `NaN`, `pd.NA`, `NaT`) and keep
    strings, numbers and booleans apart. Anything with a more elaborate canonical leaf
    (dates, decimals, nested objects) keeps the canonical JSON bytes and a separate tag.
    """
    if isinstance(value, np.generic):
        value = value.item()
    if value is None:
        return b"N"
    if value is pd.NA:
        return b"A"
    if value is pd.NaT:
        return b"T"
    if isinstance(value, bool):
        return b"B" + (b"1" if value else b"0")
    if isinstance(value, int):
        return b"I" + str(value).encode("ascii")
    if isinstance(value, float):
        if math.isnan(value):
            return b"n"
        return b"F" + struct.pack("<d", value)
    if isinstance(value, str):
        return b"S" + value.encode("utf-8")
    if isinstance(value, bytes):
        return b"Y" + value
    encoded = json.dumps(
        canonical(value, path=path),
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return b"O" + encoded


def _little_endian(values: Any) -> np.ndarray:
    """Return a contiguous array with numeric byte order normalised to little endian."""
    array = np.asarray(values)
    if array.dtype.byteorder not in ("=", "<", "|"):
        array = array.astype(array.dtype.newbyteorder("<"))
    return np.ascontiguousarray(array)

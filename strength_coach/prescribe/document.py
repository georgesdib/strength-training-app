"""The saved prescription document: a faithful, versioned JSON round-trip.

`PrescriptionInputs` is the engine's whole input. This module turns one into bytes and back
without a database or `config/`, so a saved prescription can be replayed anywhere and a bug
report can carry its own inputs.

It deliberately does **not** reuse `canonical.py`. The fingerprint canonicaliser sorts mappings
and encodes a list and a tuple with the same tag — right for hashing, wrong for replay, because
mapping insertion order and container kind are part of the input. This codec preserves insertion
order, container kind, dataframe dtypes, the index, and the *kind* of a missing value
(`None`, `NaN`, `pd.NA`, `NaT`).

The format is internal and versioned: an unknown format version or document schema is rejected,
never migrated. It is not a published schema and carries no compatibility promise.

`dumps` is deterministic: two dumps of the same document are byte-identical.
"""

from __future__ import annotations

import datetime as dt
import importlib
import json
import math
from dataclasses import fields, is_dataclass
from decimal import Decimal
from pathlib import Path, PurePath
from types import MappingProxyType
from typing import Any, cast

import numpy as np
import pandas as pd

DOCUMENT_FORMAT = "strength-coach/prescription-document"
DOCUMENT_FORMAT_VERSION = 1

#: Dataclass types outside this namespace are never imported from a saved file.
_ALLOWED_TYPE_PREFIX = "strength_coach."


class DocumentError(ValueError):
    """A saved document is malformed, unsupported, or not a prescription document."""

    code = "input.document"


# --- public API ------------------------------------------------------------


def dumps(document: Any, *, pretty: bool = False) -> str:
    """Render a `PrescriptionInputs` in the saved-document format."""
    from strength_coach.prescribe.inputs import PrescriptionInputs

    if not isinstance(document, PrescriptionInputs):
        raise DocumentError(
            f"can only render a PrescriptionInputs, got {type(document).__name__}"
        )
    envelope = {
        "format": DOCUMENT_FORMAT,
        "format_version": DOCUMENT_FORMAT_VERSION,
        "document": _encode(document, path="document"),
    }
    if pretty:
        body = json.dumps(envelope, indent=2, sort_keys=True, allow_nan=False)
    else:
        body = json.dumps(
            envelope, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
    return body + "\n"


def loads(text: str) -> Any:
    """Parse a saved document back into a `PrescriptionInputs`.

    An unknown envelope format, format version or document schema raises `DocumentError`;
    nothing is migrated or guessed.
    """
    from strength_coach.prescribe.inputs import PrescriptionInputs

    try:
        envelope = json.loads(text)
    except json.JSONDecodeError as exc:
        raise DocumentError(f"not JSON: {exc}") from exc
    if not isinstance(envelope, dict):
        raise DocumentError("a saved document must be a JSON object")
    if envelope.get("format") != DOCUMENT_FORMAT:
        raise DocumentError(
            f"not a prescription document (format {envelope.get('format')!r})"
        )
    version = envelope.get("format_version")
    if version != DOCUMENT_FORMAT_VERSION:
        raise DocumentError(
            f"unsupported document format version {version!r}; "
            f"this build reads {DOCUMENT_FORMAT_VERSION}"
        )
    if "document" not in envelope:
        raise DocumentError("saved document has no 'document' body")
    decoded = _decode(envelope["document"], path="document")
    if not isinstance(decoded, PrescriptionInputs):
        raise DocumentError(
            f"saved document holds a {type(decoded).__name__}, not PrescriptionInputs"
        )
    return decoded


def write(path: str | Path, document: Any, *, pretty: bool = False) -> None:
    """Write a document to `path` in the saved-document format."""
    Path(path).write_text(dumps(document, pretty=pretty), encoding="utf-8")


def read(path: str | Path) -> Any:
    """Read a document from `path`."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise DocumentError(f"cannot read {path}: {exc}") from exc
    return loads(text)


# --- encoding --------------------------------------------------------------


def _encode(value: Any, *, path: str) -> Any:
    """Encode one value into JSON-safe tagged data, preserving its kind."""
    if value is None:
        return {"$": "none"}
    if value is pd.NA:
        return {"$": "pdna"}
    if value is pd.NaT:
        return {"$": "nat"}
    if isinstance(value, pd.Timestamp):
        return {"$": "timestamp", "value": value.isoformat()}
    if isinstance(value, np.datetime64):
        return {"$": "timestamp", "value": pd.Timestamp(value).isoformat()}
    if isinstance(value, np.generic):
        return _encode(value.item(), path=path)
    if isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if math.isnan(value):
            return {"$": "nan"}
        if math.isinf(value):
            return {"$": "inf", "sign": "inf" if value > 0 else "-inf"}
        return value
    if isinstance(value, bytes):
        return {"$": "bytes", "hex": value.hex()}
    if isinstance(value, Decimal):
        return {"$": "decimal", "value": str(value)}
    if isinstance(value, dt.datetime):
        return {"$": "datetime", "value": value.isoformat()}
    if isinstance(value, dt.date):
        return {"$": "date", "value": value.isoformat()}
    if isinstance(value, PurePath):
        return {"$": "path", "value": str(value)}
    if isinstance(value, (MappingProxyType, dict)):
        kind = "mappingproxy" if isinstance(value, MappingProxyType) else "dict"
        return {
            "$": kind,
            "items": [
                [_encode(key, path=f"{path}.key"), _encode(item, path=f"{path}[{key!r}]")]
                for key, item in value.items()
            ],
        }
    if isinstance(value, list):
        return {
            "$": "list",
            "items": [
                _encode(item, path=f"{path}[{index}]")
                for index, item in enumerate(value)
            ],
        }
    if isinstance(value, tuple):
        return {
            "$": "tuple",
            "items": [
                _encode(item, path=f"{path}[{index}]")
                for index, item in enumerate(value)
            ],
        }
    if isinstance(value, set):
        return {"$": "set", "items": _encode_sorted(value, path=path)}
    if isinstance(value, frozenset):
        return {"$": "frozenset", "items": _encode_sorted(value, path=path)}
    if isinstance(value, pd.DataFrame):
        return _encode_frame(value, path=path)
    if is_dataclass(value) and not isinstance(value, type):
        type_path = f"{type(value).__module__}.{type(value).__qualname__}"
        return {
            "$": "dataclass",
            "type": type_path,
            "fields": [
                [field.name, _encode(getattr(value, field.name), path=f"{path}.{field.name}")]
                for field in fields(value)
            ],
        }
    raise DocumentError(f"{path}: unsupported value of type {type(value).__name__}")


def _encode_sorted(values: Any, *, path: str) -> list[Any]:
    """Encode a set deterministically, independent of iteration order."""
    encoded = [_encode(item, path=f"{path}[]") for item in values]
    encoded.sort(key=lambda item: json.dumps(item, sort_keys=True))
    return encoded


def _encode_frame(frame: pd.DataFrame, *, path: str) -> dict[str, Any]:
    """Encode a dataframe with its columns, dtypes, index and per-cell values."""
    return {
        "$": "dataframe",
        "columns": [_encode(column, path=f"{path}.columns") for column in frame.columns],
        "column_names": [
            _encode(name, path=f"{path}.columns.names") for name in frame.columns.names
        ],
        "columns_dtype": str(frame.columns.dtype),
        "index_names": [
            _encode(name, path=f"{path}.index.names") for name in frame.index.names
        ],
        "index_type": f"{type(frame.index).__module__}.{type(frame.index).__qualname__}",
        "index_dtype": str(frame.index.dtype),
        "index_values": [
            _encode(value, path=f"{path}.index") for value in frame.index
        ],
        "dtypes": [str(dtype) for dtype in frame.dtypes],
        "data": [
            [
                _encode_cell(cell, path=f"{path}.{frame.columns[position]}")
                for cell in frame.iloc[:, position].tolist()
            ]
            for position in range(len(frame.columns))
        ],
        "attrs": _encode(dict(frame.attrs), path=f"{path}.attrs"),
    }


def _encode_cell(value: Any, *, path: str) -> Any:
    """Encode one dataframe cell, distinguishing `None` from `NaN` and `pd.NA`."""
    if value is None:
        return {"$": "none"}
    if value is pd.NA:
        return {"$": "pdna"}
    if value is pd.NaT:
        return {"$": "nat"}
    if isinstance(value, float) and math.isnan(value):
        return {"$": "nan"}
    if isinstance(value, float) and math.isinf(value):
        return {"$": "inf", "sign": "inf" if value > 0 else "-inf"}
    return _encode(value, path=path)


# --- decoding --------------------------------------------------------------


def _decode(value: Any, *, path: str) -> Any:
    """Decode one tagged value, rejecting tags this version does not know."""
    if not isinstance(value, dict):
        return value
    kind = value.get("$")
    if kind is None:
        raise DocumentError(f"{path}: expected a tagged value")
    if kind == "none":
        return None
    if kind == "pdna":
        return pd.NA
    if kind == "nat":
        return pd.NaT
    if kind == "nan":
        return float("nan")
    if kind == "inf":
        return float("inf") if value.get("sign") == "inf" else float("-inf")
    if kind == "timestamp":
        return pd.Timestamp(value["value"])
    if kind == "datetime":
        return dt.datetime.fromisoformat(value["value"])
    if kind == "date":
        return dt.date.fromisoformat(value["value"])
    if kind == "bytes":
        return bytes.fromhex(value["hex"])
    if kind == "decimal":
        return Decimal(value["value"])
    if kind == "path":
        return Path(value["value"])
    if kind in {"dict", "mappingproxy"}:
        decoded = {
            _decode(key, path=f"{path}.key"): _decode(item, path=f"{path}[{key!r}]")
            for key, item in value["items"]
        }
        return MappingProxyType(decoded) if kind == "mappingproxy" else decoded
    if kind == "list":
        return [_decode(item, path=f"{path}[{index}]") for index, item in enumerate(value["items"])]
    if kind == "tuple":
        return tuple(
            _decode(item, path=f"{path}[{index}]") for index, item in enumerate(value["items"])
        )
    if kind == "set":
        return {_decode(item, path=f"{path}") for item in value["items"]}
    if kind == "frozenset":
        return frozenset(_decode(item, path=f"{path}") for item in value["items"])
    if kind == "dataframe":
        return _decode_frame(value, path=path)
    if kind == "dataclass":
        return _decode_dataclass(value, path=path)
    raise DocumentError(f"{path}: unknown tag {kind!r}")


def _decode_dataclass(obj: dict[str, Any], *, path: str) -> Any:
    """Rebuild a dataclass through its constructor so its invariants still run."""
    cls = _resolve_type(obj["type"], path=path)
    values = {
        name: _decode(value, path=f"{path}.{name}") for name, value in obj["fields"]
    }
    init_fields = {field.name for field in fields(cls) if field.init}
    instance = cls(**{name: value for name, value in values.items() if name in init_fields})
    for name, value in values.items():
        if name not in init_fields:
            object.__setattr__(instance, name, value)
    return instance


def _resolve_type(type_path: Any, *, path: str) -> type:
    """Import an allowlisted dataclass type by its qualified name."""
    if not isinstance(type_path, str) or not type_path.startswith(_ALLOWED_TYPE_PREFIX):
        raise DocumentError(f"{path}: unsupported document type {type_path!r}")
    module_name, _, name = type_path.rpartition(".")
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        raise DocumentError(f"{path}: cannot import {module_name}: {exc}") from exc
    target = getattr(module, name, None)
    if not isinstance(target, type) or not is_dataclass(target):
        raise DocumentError(f"{path}: {type_path!r} is not a dataclass")
    return target


def _decode_frame(obj: dict[str, Any], *, path: str) -> pd.DataFrame:
    """Rebuild a dataframe with its columns, index, dtypes and missing-value kinds."""
    columns = [_decode(column, path=f"{path}.columns") for column in obj["columns"]]
    column_names = [
        _decode(name, path=f"{path}.columns.names") for name in obj["column_names"]
    ]
    columns_index = _build_column_index(columns, column_names, obj["columns_dtype"])
    index_names = [
        _decode(name, path=f"{path}.index.names") for name in obj["index_names"]
    ]
    index_values = [
        _decode(value, path=f"{path}.index") for value in obj["index_values"]
    ]
    index = _build_index(
        index_values, index_names, obj["index_dtype"], obj.get("index_type")
    )

    series = [
        _decode_series(
            [_decode_cell(cell, path=f"{path}.data") for cell in column_data],
            dtype,
            path=f"{path}.data[{position}]",
        )
        for position, (column_data, dtype) in enumerate(
            zip(obj["data"], obj["dtypes"], strict=True)
        )
    ]
    if series:
        frame = pd.concat(series, axis=1)
        frame.columns = columns_index
        frame.index = index
    else:
        frame = pd.DataFrame(index=index, columns=columns_index)
    frame.attrs = _decode(obj["attrs"], path=f"{path}.attrs")
    return frame


def _decode_cell(value: Any, *, path: str) -> Any:
    """Decode one dataframe cell, falling back to the general tagged decoder."""
    if isinstance(value, dict) and "$" in value:
        return _decode(value, path=path)
    return value


def _decode_series(values: list[Any], dtype: str, *, path: str) -> pd.Series:
    """Build one column as a Series with the recorded dtype."""
    try:
        if dtype == "object":
            return pd.Series(values, dtype=object)
        if dtype.startswith("datetime64"):
            return pd.Series(pd.to_datetime(values)).astype(cast(Any, dtype))
        if dtype.startswith("timedelta64"):
            return pd.Series(pd.to_timedelta(values)).astype(cast(Any, dtype))
        if dtype in {"Float64", "Int64", "UInt64", "boolean", "string"}:
            return pd.Series(pd.array(values, dtype=cast(Any, dtype)))
        return pd.Series(values, dtype=dtype)
    except (TypeError, ValueError, OverflowError) as exc:
        raise DocumentError(f"{path}: cannot restore {dtype} column: {exc}") from exc


def _build_column_index(
    values: list[Any], names: list[Any], dtype: str
) -> pd.Index:
    """Build the columns index, including a MultiIndex when it had levels."""
    if len(names) > 1:
        return pd.MultiIndex.from_tuples(values, names=names)
    name = names[0] if names else None
    if dtype == "object":
        return pd.Index(values, dtype=object, name=name)
    return pd.Index(values, dtype=dtype, name=name)


def _build_index(
    values: list[Any], names: list[Any], dtype: str, index_type: str | None
) -> pd.Index:
    """Build the row index, including a RangeIndex or MultiIndex when it had one."""
    if len(names) > 1:
        return pd.MultiIndex.from_tuples(values, names=names)
    name = names[0] if names else None
    if index_type == "pandas.RangeIndex":
        if not values:
            return pd.RangeIndex(0, name=name)
        step = values[1] - values[0] if len(values) > 1 else 1
        return pd.RangeIndex(
            start=values[0], stop=values[-1] + step, step=step, name=name
        )
    try:
        if dtype.startswith("datetime64"):
            return pd.Index(pd.to_datetime(values), dtype=dtype, name=name)
        if dtype.startswith("timedelta64"):
            return pd.Index(pd.to_timedelta(values), dtype=dtype, name=name)
        return pd.Index(values, dtype=dtype, name=name)
    except (TypeError, ValueError) as exc:
        raise DocumentError(f"cannot restore index {dtype}: {exc}") from exc

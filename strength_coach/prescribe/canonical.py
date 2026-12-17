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
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from decimal import Decimal
from pathlib import PurePath
from typing import Any


def dtype_info(dtype) -> dict:
    """Describe a pandas dtype structurally, including ordered categoricals."""
    info = {
        "type": f"{type(dtype).__module__}.{type(dtype).__qualname__}",
        "str": str(dtype),
    }
    if hasattr(dtype, "categories"):
        info["categories"] = canonical(list(dtype.categories), path="dtype.categories")
        info["ordered"] = bool(getattr(dtype, "ordered", False))
    return info


def canonical(value, *, path: str = "input"):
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
        return canonical(value.item(), path=path)
    raise TypeError(f"{path}: unsupported fingerprint input {type(value).__name__}")


def canonical_json(value: Any, *, path: str = "input") -> str:
    """The canonical JSON body used for fingerprints and input hashes.

    `sort_keys` and the compact separators are part of the contract: a fingerprint computed with
    different separators is a different fingerprint for the same input.
    """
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

"""What the Python settings rules answered before the core took them over (issue #172).

`tests/fixtures/config_core/` was written at commit a9c8c90 by the Python code that step 2C then
deleted: every setting at and around each limit and with wrong types, old saved forms, and the
combinations that span several settings. It holds its own copy of the configuration documents, so
tuning a value in `config/` does not touch it. Nothing regenerates it: a difference means a rule
changed.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from tests.test_rust_prescriber import RUST_CLI

FIXTURES = Path(__file__).parent / "fixtures" / "config_core"


@dataclass(frozen=True)
class Case:
    """One set of saved changes and the answer of the Python rules.

    `saving` runs the checks a save must pass. `refused` is Python's error. `policies_refused` is
    the error it gave only later, when a page or a plan read the saved changes.
    """

    name: str
    overrides: dict[str, Any]
    saving: bool
    guarded_confirmed: bool
    refused: str | None = None
    #: The changes as Python stored them.
    saved: dict[str, Any] | None = None
    #: What differs from the defaults: settings, and `policy.field` values.
    values: dict[str, Any] | None = None
    policies_refused: str | None = None
    policies: dict[str, Any] | None = None


@lru_cache(maxsize=1)
def documents() -> dict[str, Any]:
    return json.loads((FIXTURES / "documents.json").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def defaults() -> dict[str, Any]:
    """`definitions`, `landmark_groups`, `values` and `policies` with nothing saved."""
    return json.loads((FIXTURES / "defaults.json").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def cases() -> tuple[Case, ...]:
    lines = (FIXTURES / "cases.jsonl").read_text(encoding="utf-8").splitlines()
    return tuple(Case(**json.loads(line)) for line in lines)


def request(
    rows: list[dict[str, Any]], *, on_date: str = "2026-06-01",
    saving: Mapping[str, Any] | None = None, docs: Mapping[str, Any] | None = None,
) -> str:
    return json.dumps({
        "config_schema_version": 1,
        "documents": dict(docs or documents()),
        "settings_rows": rows,
        "for_date": on_date,
        "saving": saving,
    })


def call(body: str) -> dict[str, Any]:
    """Run `--config-only`; an error document has `status` and `error`."""
    done = subprocess.run(
        [str(RUST_CLI), "--config-only"], input=body, capture_output=True, text=True, timeout=60,
    )
    assert done.returncode in (0, 2), done.stderr
    return json.loads(done.stdout)


def errors(result: Mapping[str, Any]) -> list[dict[str, str]]:
    return result["error"]["errors"] if "error" in result else []


@lru_cache(maxsize=1)
def answers() -> tuple[dict[str, Any], ...]:
    """The core's answer to every case, in order."""
    def one(case: Case) -> dict[str, Any]:
        rows = [{"profile_id": 1, "effective_from": "2026-01-01", "overrides": case.overrides}]
        saving = {"guarded_confirmed": case.guarded_confirmed} if case.saving else None
        return call(request(rows, saving=saving))

    with ThreadPoolExecutor(4) as pool:
        return tuple(pool.map(one, cases()))

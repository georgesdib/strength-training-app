"""Settings changes that the core and the previous Python rules must treat alike (issue #172)."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from strength_coach.utils import config_io
from tests.test_rust_prescriber import RUST_CLI

#: Documents the core owns. The core refuses any other key.
CORE_DOCUMENTS = (
    "catalogue", "continuity_calibration", "deload", "e1rm_decay", "exercise_demands",
    "exposure", "fatigue_fitness", "injuries", "injury_preference", "minimum_session",
    "patterns", "programme_rules", "recovery_guard", "role_quality", "schemes", "selection",
    "selection_comparability", "selection_tax", "session_types", "settings_defaults",
    "settings_registry", "stress", "taxonomy", "technique_throttle", "template_resolver",
    "thresholds", "undulation", "volume", "volume_indirect", "warmup",
)


@dataclass(frozen=True)
class Case:
    """One set of saved changes. `saving` runs the checks a save must pass."""

    name: str
    overrides: dict[str, Any]
    saving: bool = True
    guarded_confirmed: bool = True


@lru_cache(maxsize=1)
def documents() -> dict[str, Any]:
    return {key: config_io.load_yaml(key)[0] for key in CORE_DOCUMENTS}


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


def run(cases: list[Case]) -> list[dict[str, Any]]:
    def one(case: Case) -> dict[str, Any]:
        rows = [{"profile_id": 1, "effective_from": "2026-01-01", "overrides": case.overrides}]
        saving = {"guarded_confirmed": case.guarded_confirmed} if case.saving else None
        return call(request(rows, saving=saving))

    with ThreadPoolExecutor(4) as pool:
        return list(pool.map(one, cases))


#: Kinds of value that a setting of each kind must refuse.
WRONG_TYPE: Mapping[str, tuple[Any, ...]] = {
    "bool": (1, "true", None),
    "int": (1.5, 2.0, True, "3", None),
    "float": (True, "0.5", None, [1.0]),
    "str": (1, None, ["x"]),
    "table": ([], "x", None),
    "list": ({}, "x", None),
}


def one_setting_at_a_time() -> Iterator[Case]:
    """Every setting at each bound, just outside it, at each choice, and with a wrong type."""
    from strength_coach import settings_registry

    for setting in settings_registry.SETTINGS:
        values: list[Any] = [setting.default, *WRONG_TYPE[setting.kind], *setting.choices]
        if setting.kind == "bool":
            values += [True, False]
        if setting.choices:
            values.append("not a choice")
        step = 1 if setting.kind == "int" else 0.25
        for bound, outside in ((setting.minimum, -step), (setting.maximum, step)):
            if bound is not None:
                inside = int(bound) if setting.kind == "int" else bound
                values += [inside, inside + outside]
                if setting.kind == "float" and float(bound).is_integer():
                    values.append(int(bound))  # A whole number is a valid decimal setting.
        for value in values:
            yield Case(f"{setting.key}={json.dumps(value)}", {setting.key: value})


_BAND = {"min_score": 0.7, "factor": 1.0, "rir_bump": 0}
_GUARD = "recovery_guard.override"
_SCOPE = "deload.reactive.local.scope_confidences"

#: Old saved forms, several settings together, and the inside of tables and lists.
COMBINATIONS: tuple[Case, ...] = (
    Case("nothing changed", {}),
    Case("old top set ask", {"resolver.top_set.mode": "ask"}, saving=False),
    Case("old top set on", {"resolver.top_set.mode": "on"}, saving=False),
    Case("retired anchor", {"deload.scheduled.anchor_required": True}, saving=False),
    Case("old guard hours", {_GUARD: {"windows_hours": {"upper": 12, "lower_1rm": 72}}},
         saving=False),
    Case("old guard hours saved", {_GUARD: {"lookback_days": 9, "windows_hours": {"upper": 25}}}),
    Case("guard hours and days", {_GUARD: {"windows_hours": {"upper": 12},
                                           "windows_days": {"upper": 1}}}, saving=False),
    Case("guard hours zero", {_GUARD: {"windows_hours": {"upper": 0}}}, saving=False),
    Case("guard hours text", {_GUARD: {"windows_hours": {"upper": "12"}}}, saving=False),
    Case("guard hours list", {_GUARD: {"windows_hours": [12]}}, saving=False),
    Case("guard unknown field", {_GUARD: {"windows": {}}}),
    Case("guard unknown window", {_GUARD: {"windows_days": {"arms": 2}}}),
    Case("guard window zero", {_GUARD: {"windows_days": {"upper": 0}}}),
    Case("guard window decimal", {_GUARD: {"windows_days": {"upper": 1.5}}}),
    Case("guard lookback zero", {_GUARD: {"lookback_days": 0}}),
    Case("guard lookback decimal", {_GUARD: {"lookback_days": 2.0}}),
    Case("guard symptom zero", {_GUARD: {"active_back_symptom_days": 0}}),
    Case("guard symptom negative", {_GUARD: {"active_back_symptom_days": -1}}),
    Case("guard windows empty", {_GUARD: {"windows_days": {}}}),
    Case("unknown setting", {"resolver.nonsense": 1}),
    Case("unknown setting read", {"resolver.nonsense": 1}, saving=False),
    Case("guarded not confirmed", {"spinal.override": {"cap": 7}}, guarded_confirmed=False),
    Case("spinal cap only", {"spinal.override": {"cap": 7}}),
    Case("spinal cap zero", {"spinal.override": {"cap": 0}}),
    Case("spinal costs text", {"spinal.override": {"costs": {"rdl": "2"}}}),
    Case("spinal costs list", {"spinal.override": {"costs": [2]}}),
    Case("spinal costs empty", {"spinal.override": {"costs": {}}}),
    Case("budget totals dropped", {"budget": {"weekly_total": 90, "tolerance": 0.2}}),
    Case("budget not a table", {"budget": [1]}),
    Case("target RIR low above high", {"vbt.target_rir_low": 4, "vbt.target_rir_high": 2}),
    Case("target RIR low above default high", {"vbt.target_rir_low": 4}),
    Case("target RIR equal", {"vbt.target_rir_low": 1, "vbt.target_rir_high": 1}),
    Case("fit RIR reversed", {"vbt.fit_rir_low": 3, "vbt.fit_rir_high": 2}),
    Case("reps reversed", {"vbt.reps_min": 9, "vbt.reps_max": 3}),
    Case("fallback below extrapolation", {"vbt.load_median_fallback_fraction": 0.05}),
    Case("flare gap", {"injuries.flare_severity.mild_max_level": 1,
                       "injuries.flare_severity.full_min_level": 3}),
    Case("flare moved", {"injuries.flare_severity.mild_max_level": 2,
                         "injuries.flare_severity.full_min_level": 3}),
    Case("flare overlap", {"injuries.flare_severity.full_min_level": 1}),
    Case("back region moved", {"injuries.policy.back_flare_region": "knee"}),
    Case("bands empty", {"load_adjustment.factor_bands": []}),
    Case("bands ascending", {"load_adjustment.factor_bands": [
        {**_BAND, "min_score": 0.2}, {**_BAND, "min_score": 0.5}]}),
    Case("bands factor rises", {"load_adjustment.factor_bands": [
        {**_BAND, "factor": 0.8}, {**_BAND, "min_score": 0.5, "factor": 0.9}]}),
    Case("bands bump falls", {"load_adjustment.factor_bands": [
        {**_BAND, "rir_bump": 2}, {**_BAND, "min_score": 0.5, "rir_bump": 1}]}),
    Case("bands factor too high", {"load_adjustment.factor_bands": [{**_BAND, "factor": 1.1}]}),
    Case("bands factor zero", {"load_adjustment.factor_bands": [{**_BAND, "factor": 0}]}),
    Case("bands score too high", {"load_adjustment.factor_bands": [{**_BAND, "min_score": 2}]}),
    Case("bands bump negative", {"load_adjustment.factor_bands": [{**_BAND, "rir_bump": -1}]}),
    Case("bands bump decimal", {"load_adjustment.factor_bands": [{**_BAND, "rir_bump": 1.0}]}),
    Case("bands field missing", {"load_adjustment.factor_bands": [{"min_score": 0.5}]}),
    Case("bands not a table", {"load_adjustment.factor_bands": [1]}),
    Case("bands valid", {"load_adjustment.factor_bands": [
        _BAND, {"min_score": 0, "factor": 0.8, "rir_bump": 1}]}),
    Case("weights all zero", {"load_adjustment.lift.weights.e1rm": 0.0,
                              "load_adjustment.lift.weights.rir": 0.0,
                              "load_adjustment.lift.weights.vbt": 0.0}),
    Case("corroborating empty", {"load_adjustment.lift.corroborating": []}),
    Case("corroborating unknown", {"load_adjustment.lift.corroborating": ["pulse"]}),
    Case("corroborating twice", {"load_adjustment.lift.corroborating": ["rir", "rir"]}),
    Case("corroborating number", {"load_adjustment.lift.corroborating": [1]}),
    Case("confidences empty", {_SCOPE: []}),
    Case("confidences unknown", {_SCOPE: ["certain"]}),
    Case("confidences twice", {_SCOPE: ["likely", "Likely "]}),
    Case("confidences one", {_SCOPE: ["likely"]}),
)


def all_cases() -> list[Case]:
    return [*one_setting_at_a_time(), *COMBINATIONS]

"""The resolved configuration, as the Rust core returns it (issue #172).

The core owns the rules: defaults, the saved row that applies on a date, the local overlay and
every check. This module reads the documents, sends them with all saved settings rows to
`resolver-cli --config-only`, and keeps the answer in memory. There is no Python fallback: when
the core is missing, slow or refuses the configuration, the caller gets a `CoreConfigError`.

Results are cached by the stamp of every document and the exact saved rows. One answer covers all
dates until the next saved row, so a request makes at most one core call.
"""

from __future__ import annotations

import json
import threading
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

import yaml

from strength_coach.utils import config_io

CONFIG_SCHEMA_VERSION = 1

#: The documents the core owns. Every other document in `config_io` belongs to Python.
CORE_DOCUMENTS = (
    "catalogue", "continuity_calibration", "deload", "e1rm_decay", "exercise_demands",
    "exercise_demands_local", "exposure", "fatigue_fitness", "injuries", "injury_preference",
    "minimum_session", "patterns", "programme_rules", "recovery_guard", "role_quality", "schemes", "selection",
    "selection_comparability", "selection_tax", "session_types", "settings_defaults",
    "settings_registry", "stress", "taxonomy", "technique_throttle", "template_resolver",
    "thresholds", "undulation", "volume", "volume_indirect", "volume_local", "warmup",
)

CLI_PATH_KEY = "rust_resolver.cli_path"
TIMEOUT_KEY = "rust_resolver.timeout_seconds"

#: Before every saved row: the effective date of a change that belongs to no stored row.
_ALWAYS = "0001-01-01"
#: Results kept. A handful of profiles are in use at once (today, a forecast, a comparison).
_CACHE_SIZE = 32


@dataclass(frozen=True)
class ConfigProblem:
    """One error in the configuration, by document and key."""

    document: str
    key: str
    message: str

    def __str__(self) -> str:
        """The message, with the place it is about unless the message already names it."""
        name = self.key if self.document == "settings_profile" else f"{self.document} {self.key}"
        named = bool(self.key) and self.key in self.message
        return self.message if named or not name.strip() else f"{name.strip()}: {self.message}"


class CoreConfigError(Exception):
    """The configuration cannot be used.

    `problems` lists what the core refused. It is empty when the core itself could not run;
    `cause` then says why, without the advice for the server's owner.
    """

    def __init__(
        self, message: str, problems: Sequence[ConfigProblem] = (), *, cause: str = "",
    ) -> None:
        super().__init__(message)
        self.problems = tuple(problems)
        self.cause = cause or message

    @property
    def code(self) -> str:
        return "invalid_config" if self.problems else "core_unavailable"


@dataclass(frozen=True)
class SettingDefinition:
    """One editable setting, as `config/settings-registry.v1.yaml` declares it."""

    key: str
    group: str
    label: str
    kind: str
    default: Any
    source: str
    classification: str
    description: str
    minimum: float | None = None
    maximum: float | None = None
    choices: tuple[str, ...] = ()


@dataclass(frozen=True)
class Definitions:
    """The settings that exist. They depend on the documents only, not on saved changes."""

    settings: tuple[SettingDefinition, ...]
    by_key: Mapping[str, SettingDefinition]
    landmark_groups: tuple[str, ...]


@dataclass(frozen=True)
class CoreConfig:
    """The configuration in force from `effective_from` up to, not including, `applies_until`."""

    definitions: Definitions
    profile_id: int | None
    effective_from: str | None
    applies_until: str | None
    #: The saved changes in their current form, and every setting with those changes applied.
    overrides: Mapping[str, Any]
    values: Mapping[str, Any]
    resolved_policies: Mapping[str, Any] | None
    policy_errors: tuple[ConfigProblem, ...] = ()

    @property
    def policies(self) -> Mapping[str, Any]:
        """The feature policies; raises when a saved combination breaks one of them."""
        if self.resolved_policies is None:
            raise _refused(self.policy_errors)
        return self.resolved_policies

    def covers(self, on_date: str) -> bool:
        return (self.effective_from or "") <= on_date and (
            self.applies_until is None or on_date < self.applies_until
        )


@dataclass(frozen=True)
class _Host:
    """Where the core is and how long it may take. The core cannot resolve these two itself."""

    cli_path: str
    timeout_seconds: int


_Stamp = tuple[tuple[str, str, int, int], ...]
#: The saved rows as stored: id, effective date, changes as JSON text. Newest first.
_Rows = tuple[tuple[int, str, str], ...]
_lock = threading.RLock()
_results: OrderedDict[tuple[_Stamp, _Rows], list[CoreConfig]] = OrderedDict()
_by_overrides: OrderedDict[tuple[_Stamp, str], CoreConfig] = OrderedDict()
_definitions: OrderedDict[_Stamp, Definitions] = OrderedDict()


def clear_cache() -> None:
    with _lock:
        _results.clear()
        _by_overrides.clear()
        _definitions.clear()


def document_paths(volume: Path | None = None) -> dict[str, Path]:
    """Every core-owned document that exists. `volume` replaces that file and its overlay."""
    found = {key: config_io.document_path(key) for key in CORE_DOCUMENTS}
    if volume is not None:
        found["volume"] = volume
        found["volume_local"] = volume.with_name("volume.local.yaml")
    return {
        key: path for key, path in found.items()
        if key not in config_io.OPTIONAL_DOCUMENTS or path.is_file()
    }


def read_documents(paths: Mapping[str, Path]) -> dict[str, Any]:
    """The parsed documents, unmerged. An empty file is an empty document."""
    found = {}
    for key, path in paths.items():
        try:
            found[key] = config_io.load_yaml(key, path)[0] or {}
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            where = f" (line {mark.line + 1})" if mark is not None else ""
            raise _refused([ConfigProblem(
                key, "", f"{path.name} is not valid YAML{where}",
            )]) from exc
    return found


def for_connection(
    conn: Any, on_date: str, *, reach: Mapping[str, Any] | None = None,
) -> CoreConfig:
    """The configuration in force on `on_date` with the athlete's saved changes.

    `reach` replaces the saved path or time limit of the core (None means the shipped default),
    so a save can correct a path that no longer works.
    """
    day = str(on_date)
    paths = document_paths()
    stamp = _stamp(paths)
    saved = _saved_rows(conn)
    with _lock:
        results = _results.get((stamp, saved), [])
        found = next((result for result in results if result.covers(day)), None)
        if found is None:
            rows = _parsed(saved)
            host = _host(paths, {**_applying(rows, day), **(reach or {})})
            found = _call(paths, stamp, rows, day, host)
            _keep(_by_overrides, (stamp, _text(found.overrides)), found)
            results = [*results, found]
        _keep(_results, (stamp, saved), results)
        return found


def for_overrides(
    overrides: Mapping[str, Any] | None = None, *, volume: Path | None = None,
) -> CoreConfig:
    """The configuration for one set of changes, whether or not it is saved.

    `volume` reads another volume document, and the local overlay beside it.
    """
    paths = document_paths(volume)
    stamp = _stamp(paths)
    body = _text(overrides or {})
    with _lock:
        found = _by_overrides.get((stamp, body))
        if found is None:
            rows = [_row(None, _ALWAYS, json.loads(body))] if overrides else []
            found = _call(paths, stamp, rows, _ALWAYS, _host(paths, overrides or {}))
            _keep(_by_overrides, (stamp, body), found)
        return found


def check_save(
    conn: Any, overrides: Mapping[str, Any], effective_from: str, *, guarded_confirmed: bool,
) -> CoreConfig:
    """Run the checks a save must pass and return the configuration it would give.

    The core is reached through the path being saved, so a wrong path cannot be stored.
    """
    paths = document_paths()
    rows = [_row(None, effective_from, overrides), *_parsed(_saved_rows(conn))]
    with _lock:
        return _call(
            paths, _stamp(paths), rows, effective_from, _host(paths, overrides),
            saving={"guarded_confirmed": guarded_confirmed},
        )


def remember_save(conn: Any, checked: CoreConfig, profile_id: int) -> None:
    """Keep the answer of `check_save` for the row that was stored, so nobody asks again."""
    stamp = _stamp(document_paths())
    stored = replace(checked, profile_id=profile_id)
    with _lock:
        _keep(_results, (stamp, _saved_rows(conn)), [stored])
        _keep(_by_overrides, (stamp, _text(stored.overrides)), stored)


def definitions() -> Definitions:
    """Every setting that exists. Any result for the current documents answers this."""
    stamp = _stamp(document_paths())
    with _lock:
        found = _definitions.get(stamp)
    return found if found is not None else for_overrides().definitions


# --- calling the core --------------------------------------------------------


def _saved_rows(conn: Any) -> _Rows:
    """Every saved settings row, newest first. The core chooses the one that applies."""
    from strength_coach.store import repositories

    return tuple(
        (int(cast(Any, row["profile_id"])), str(row["effective_from"]),
         str(row["overrides_json"] or "{}"))
        for row in repositories.settings_profile_history(conn)
    )


def _parsed(saved: _Rows) -> list[dict[str, Any]]:
    rows = []
    for profile_id, effective_from, text in saved:
        try:
            rows.append(_row(profile_id, effective_from, json.loads(text)))
        except ValueError as exc:
            raise _refused([ConfigProblem(
                "settings_profile", "", f"saved settings {profile_id} are not valid JSON",
            )]) from exc
    return rows


def _row(profile_id: int | None, effective_from: str, overrides: Any) -> dict[str, Any]:
    return {"profile_id": profile_id, "effective_from": effective_from, "overrides": overrides}


def _applying(rows: Sequence[Mapping[str, Any]], day: str) -> Mapping[str, Any]:
    """The changes that hold the core's own path on `day`; `rows` are newest first."""
    found = next((row["overrides"] for row in rows if row["effective_from"] <= day), {})
    return found if isinstance(found, Mapping) else {}


def _host(paths: Mapping[str, Path], overrides: Mapping[str, Any]) -> _Host:
    """The core's path and time limit, from the saved changes or the shipped defaults.

    A saved value of the wrong type is left for the core to refuse by name.
    """
    shipped = (config_io.load_yaml("settings_defaults", paths["settings_defaults"])[0] or {}).get(
        "defaults"
    ) or {}
    path, timeout = overrides.get(CLI_PATH_KEY), overrides.get(TIMEOUT_KEY)
    if not isinstance(path, str):
        path = str(shipped.get(CLI_PATH_KEY) or "")
    if not isinstance(timeout, int) or isinstance(timeout, bool):
        timeout = int(shipped.get(TIMEOUT_KEY) or 0)
    return _Host(path, timeout)


def _call(
    paths: Mapping[str, Path], stamp: _Stamp, rows: Sequence[Mapping[str, Any]], day: str,
    host: _Host, *, saving: Mapping[str, Any] | None = None,
) -> CoreConfig:
    from strength_coach.prescribe import rust_prescriber
    from strength_coach.prescribe.resolver import ResolverBuildError

    request = {
        "config_schema_version": CONFIG_SCHEMA_VERSION,
        "documents": read_documents(paths),
        "settings_rows": rows,
        "for_date": day,
        "saving": saving,
    }
    try:
        answer = rust_prescriber._run_rust_process(
            host.cli_path, host.timeout_seconds, request, "--config-only",
        )
    except ResolverBuildError as exc:
        raise _failed(exc.details, host) from exc
    known = _definitions.get(stamp)
    if known is None:
        known = _parse_definitions(answer)
        _keep(_definitions, stamp, known)
    settings = answer["settings"]
    return CoreConfig(
        definitions=known,
        profile_id=settings["profile_id"],
        effective_from=settings["effective_from"],
        applies_until=settings["applies_until"],
        overrides=settings["overrides"],
        values=settings["values"],
        resolved_policies=answer["policies"],
        policy_errors=tuple(ConfigProblem(**row) for row in answer["policy_errors"]),
    )


def _parse_definitions(answer: Mapping[str, Any]) -> Definitions:
    settings = tuple(
        SettingDefinition(**{**row, "choices": tuple(row["choices"])})
        for row in answer["definitions"]
    )
    return Definitions(
        settings=settings,
        by_key={setting.key: setting for setting in settings},
        landmark_groups=tuple(answer["landmark_groups"]),
    )


def _refused(problems: Sequence[ConfigProblem]) -> CoreConfigError:
    return CoreConfigError("; ".join(map(str, problems)), problems)


def _failed(details: Mapping[str, Any], host: _Host) -> CoreConfigError:
    """Say what is wrong with the core and what to do about it."""
    problems = details.get("config_errors")
    if problems:
        return _refused([ConfigProblem(**row) for row in problems])
    where = f"The resolver core at {host.cli_path!r}"
    cause = {
        "cli_missing": f"{where} was not found",
        "cli_not_executable": f"{where} is not allowed to run",
        "cli_timeout": f"{where} did not answer within {host.timeout_seconds} seconds",
    }.get(str(details.get("rust_failure")))
    if not host.cli_path.strip():
        cause = f"The path of the resolver core ({CLI_PATH_KEY}) is empty"
    elif cause is None:
        detail = details.get("error_detail")
        cause = f"{where} failed" + (f": {detail}" if detail else "")
    return CoreConfigError(
        f"{cause}. Settings and plans cannot be read without it. Rebuild it on the server with "
        "'cargo build --manifest-path rust/Cargo.toml --release --locked -p resolver-cli', "
        "then restart the service.",
        cause=cause,
    )


# --- caching -----------------------------------------------------------------


def _stamp(paths: Mapping[str, Path]) -> _Stamp:
    """Each document's key, path, time and size, so an edited file is never answered from memory."""
    found = []
    for key, path in paths.items():
        try:
            stat = path.stat()
        except OSError as exc:
            raise _refused([ConfigProblem(key, "", f"{path.name} cannot be read")]) from exc
        found.append((key, str(path), stat.st_mtime_ns, stat.st_size))
    return tuple(found)


def _text(value: Any) -> str:
    """One text for one set of changes, whatever the order or the (frozen) container type."""
    return json.dumps(value, sort_keys=True, default=_plain)


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return dict(value)
    raise TypeError(f"a settings value cannot be a {type(value).__name__}")


def _keep(cache: OrderedDict[Any, Any], key: Any, value: Any) -> None:
    cache[key] = value
    cache.move_to_end(key)
    _trim(cache)


def _trim(cache: OrderedDict[Any, Any]) -> None:
    while len(cache) > _CACHE_SIZE:
        cache.popitem(last=False)

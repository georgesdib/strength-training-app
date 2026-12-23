"""Keep the Pyright configuration files aligned as the typing gate expands."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JSON_CONFIGS = {
    "release": "pyright.release.json",
    "standard": "pyright.standard.json",
    "typing-deep": "pyright.typing-deep.json",
}
SHARED_PATH_KEYS = ("pythonVersion", "extraPaths", "exclude")


def _configs() -> dict[str, dict]:
    with (ROOT / "pyproject.toml").open("rb") as handle:
        base = tomllib.load(handle)["tool"]["pyright"]
    return {
        "base": base,
        **{
            alias: json.loads((ROOT / filename).read_text(encoding="utf-8"))
            for alias, filename in JSON_CONFIGS.items()
        },
    }


def _report_rules(config: dict) -> dict:
    return {key: value for key, value in config.items() if key.startswith("report")}


def test_pyright_configs_share_every_report_rule() -> None:
    configs = _configs()
    expected = _report_rules(configs["base"])
    assert expected
    for name in JSON_CONFIGS:
        assert _report_rules(configs[name]) == expected, f"{name} report rules drifted"


def test_pyright_configs_share_python_and_path_settings() -> None:
    configs = _configs()
    for key in SHARED_PATH_KEYS:
        expected = configs["base"].get(key)
        for name in JSON_CONFIGS:
            assert configs[name].get(key) == expected, f"{name} {key} drifted"


def test_pyright_config_modes_are_explicit() -> None:
    configs = _configs()
    assert configs["base"]["typeCheckingMode"] == "off"
    assert configs["release"]["typeCheckingMode"] == "off"
    assert configs["standard"]["typeCheckingMode"] == "standard"
    assert configs["typing-deep"]["typeCheckingMode"] == "standard"
    assert configs["base"]["useLibraryCodeForTypes"] is False
    assert configs["standard"]["useLibraryCodeForTypes"] is False
    assert configs["release"]["useLibraryCodeForTypes"] is True
    assert configs["typing-deep"]["useLibraryCodeForTypes"] is True
    assert configs["release"]["include"] == configs["base"]["include"]
    assert set(configs["typing-deep"]["include"]) <= set(configs["standard"]["include"])

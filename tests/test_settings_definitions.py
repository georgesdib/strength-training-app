"""The setting definitions loaded from `config/settings-registry.v1.yaml` (issue #172).

The fixture holds the definitions as the code declared them before they became a document.
Change it only when a definition or one of its configured defaults changes on purpose.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from strength_coach import settings_profile, settings_registry

FIXTURE = Path(__file__).parent / "fixtures" / "settings_registry_definitions.json"


def _fields(values: dict) -> dict[str, str]:
    """Each field as JSON, so an int that became a float is a difference."""
    return {name: json.dumps(value, sort_keys=True) for name, value in values.items()}


def test_definitions_equal_the_old_ones_field_by_field() -> None:
    expected = json.loads(FIXTURE.read_text(encoding="utf-8"))
    actual = [dataclasses.asdict(setting) for setting in settings_registry.SETTINGS]

    assert [row["key"] for row in actual] == [row["key"] for row in expected]
    for old, new in zip(expected, actual, strict=True):
        assert _fields(new) == _fields(old), old["key"]


def test_a_definition_whose_default_is_missing_names_the_key() -> None:
    entry = {
        "key": "warmup.enabled", "group": "Warmup", "label": "Warmup ramp", "kind": "bool",
        "source": "warmup.v1.yaml", "default_path": ["absent"],
        "class": "prescription_policy", "description": "Attach ramp sets.",
    }

    with pytest.raises(ValueError, match="warmup.enabled"):
        settings_registry._definition(entry, {"warmup.v1.yaml": "warmup"}, {})


def test_every_default_is_the_value_in_use():
    in_use = settings_profile.resolved_registry({})
    assert set(in_use) == set(settings_registry.BY_KEY)
    wrong = {
        setting.key: (settings_registry.default_for(setting), in_use[setting.key])
        for setting in settings_registry.SETTINGS
        if not (
            settings_registry.default_for(setting) == setting.default == in_use[setting.key]
        )
    }
    assert wrong == {}

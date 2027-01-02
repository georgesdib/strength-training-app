"""Every editable setting: its type, limits, default and description.

The settings are declared in `config/settings-registry.v1.yaml`. The Rust core reads that
document, takes each default from the document that owns it, and returns the list; this module
gives it to the settings page, the CLI and search. Saved changes live in the append-only
settings profile.

`SETTINGS`, `BY_KEY` and `LANDMARK_GROUPS` are read on first use, never at import, because
importing a module must not start the core. Each use checks that no document changed, so a loop
should read them once.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from strength_coach import core_config
from strength_coach.core_config import SettingDefinition

__all__ = [
    "BY_KEY", "CLASSES", "LANDMARK_GROUPS", "SETTINGS", "SettingDefinition", "SettingsSnapshot",
    "default_for", "snapshot",
]

CLASSES = ("prescription_policy", "guarded_safety", "display")

if TYPE_CHECKING:
    SETTINGS: tuple[SettingDefinition, ...]
    BY_KEY: Mapping[str, SettingDefinition]
    #: Muscle groups with landmark settings, in document order.
    LANDMARK_GROUPS: tuple[str, ...]


def __getattr__(name: str) -> Any:
    if name == "SETTINGS":
        return core_config.definitions().settings
    if name == "BY_KEY":
        return core_config.definitions().by_key
    if name == "LANDMARK_GROUPS":
        return core_config.definitions().landmark_groups
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@dataclass(frozen=True)
class SettingsSnapshot:
    """The value of every setting when nothing is saved."""

    values: Mapping[str, Any]

    def get(self, key: str) -> Any:
        return self.values[key]


def snapshot() -> SettingsSnapshot:
    return SettingsSnapshot({
        setting.key: setting.default for setting in core_config.definitions().settings
    })


def default_for(setting: SettingDefinition, current: SettingsSnapshot | None = None) -> Any:
    """The value in use for one setting without a profile override."""
    return (current or snapshot()).values[setting.key]

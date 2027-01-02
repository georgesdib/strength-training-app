"""Canonical athlete-state vocabulary shared by the UI and the store.

The database CHECK constraints are the final authority; these tuples exist so the web layer
can render the same values instead of duplicating labels in JavaScript. Keep them in sync with
strength_coach/store/migrations/0003_athlete_state.sql (there is a test for that).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from strength_coach.utils import config_io

CONSTRAINT_KINDS = ("injury", "contraindication", "mobility", "asymmetry")
CONSTRAINT_KIND_LABELS = {
    "injury": "Injury",
    "contraindication": "Contraindication",
    "mobility": "Mobility limitation",
    "asymmetry": "Asymmetry",
}

SEVERITIES = ("hard_exclude", "caution", "monitor")
SEVERITY_LABELS = {
    "hard_exclude": "Hard exclude",
    "caution": "Caution",
    "monitor": "Monitor",
}


SUITABILITY_KEYS = ("can_do", "will_do", "feels_bad")


def suitability_defaults(document: Mapping[str, Any] | None = None) -> dict[str, bool]:
    """What a blank answer means, from `settings-defaults.v1.yaml` `suitability_defaults`.

    `document` is that file already parsed, for a build that was handed its config; without
    it the committed file is read.
    """
    if document is None:
        document, _source = config_io.load_yaml("settings_defaults")
    block = (document or {}).get("suitability_defaults")
    if (
        not isinstance(block, Mapping)
        or set(block) != set(SUITABILITY_KEYS)
        or not all(isinstance(value, bool) for value in block.values())
    ):
        raise ValueError(
            "settings-defaults.v1.yaml suitability_defaults must give true or false for "
            + ", ".join(SUITABILITY_KEYS)
        )
    return {key: block[key] for key in SUITABILITY_KEYS}


def suitability_values(rating: Mapping[str, Any] | None) -> dict[str, bool]:
    """Suitability flags with the athlete-facing defaults for absent fields.

    A missing rating is not a rating: callers must keep the unrated branch distinct. Once a
    rating row exists, an absent answer takes the configured default. Explicit null is treated
    as absent.
    """
    raw = rating or {}
    given = {key: raw.get(key) for key in SUITABILITY_KEYS}
    # A stored rating is always complete, so a replayed build never reads the configuration.
    defaults = suitability_defaults() if None in given.values() else {}
    return {
        key: defaults[key] if value is None else bool(value) for key, value in given.items()
    }


def choices(values: tuple[str, ...], labels: dict[str, str]) -> list[dict[str, str]]:
    """JSON-ready value/label options for the browser."""
    return [{"value": value, "label": labels.get(value, value.replace("_", " ").title())}
            for value in values]

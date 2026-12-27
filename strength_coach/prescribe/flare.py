"""Back-flare policy resolution shared by engine and Rust exporter.

One resolver, two consumers (issue #96 PR B): the flag-off Python
reducer and the flag-on exporter (which stamps the policy as a
candidate fact for the Rust core) must never disagree about which
items a live low-back flare holds or doses, so the decision lives
here rather than in either consumer.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def resolve_flare_policy(
    *,
    slot_flare: str | None,
    essential: bool,
    entity: Mapping[str, Any],
    power_exercise: bool,
    symptom_flare: bool | None,
) -> str:
    """Resolve the back-flare treatment for one item (DEC-SPINE-07).

    Only a live flare applies anything. Power work is untouched.
    Direct-erector work gets the dose branch; an explicit slot
    override wins next; otherwise an essential item or any
    high-fatigue spinal lift is held. Returns `none` | `hold` |
    `dose` — the candidate-fact vocabulary the core consumes.
    """
    if symptom_flare is not True or power_exercise:
        return "none"
    if slot_flare == "erector_dose" or entity.get("direct_erector", False):
        return "dose"
    if slot_flare == "hold_effort":
        return "hold"
    if essential or entity.get("high_fatigue_spinal", False):
        return "hold"
    return "none"

"""Symptom thresholds: what counts as a flare.

This lives in `domain` rather than in `rules` because the rule context, the back-signal
feature and the prescription engine all need the same answer, and a feature may not import
`rules` (AGENTS.md §4). One definition, imported everywhere (DEC-SYMPTOM-08).
"""

from __future__ import annotations


def flare_from(level: int | None) -> bool | None:
    """Whether a symptom reading counts as a flare.

    `level` is the agreed 0-3 scale. Any positive reading is a flare: level 1 is a mild
    flare (effort-only back response) and levels 2-3 are full flares. A later level-0 row is
    the only settlement, and no reading at all is None -- unknown, never "no flare".

    A recorded "settled within 48 hours" used to dismiss a level 1. It was removed on
    2026-12-08 (DEC-SYMPTOM-08): the answer was only knowable retrospectively, so live
    logging always left it unknown, and the 0 row already ends an episode.
    """
    if level is None:
        return None
    return level >= 1

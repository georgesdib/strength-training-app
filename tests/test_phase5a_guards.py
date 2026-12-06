"""Phase 5A guards: AFC work must not move the validation instrument.

These are the mechanical checks `DEC-AFC-02` requires before AFC code merges. They are
deliberately cheap: a golden hash of the prospective report and a source check that prospective
does not start consuming `workout.summary()`.

The configuration-revision assertion that used to sit beside them was retired in `DEC-AFC-12`: it
fired on every intentional config change and was satisfied by re-capturing its own constant.
A failure here means the instrument's behaviour moved. Fix the change, not the constant, unless the
2027-01-22 gate has been recorded and the commit says why the instrument changed.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from conftest import make_readiness, make_training

from strength_coach.features import prospective
from strength_coach.store import db, importer, repositories

ROOT = Path(__file__).resolve().parents[1]

# Captured from the last commit before AFC implementation (d599706, 2026-11-13);
# re-captured 2026-11-25 to include the 2026-11-24 volume-target changes.
PROSPECTIVE_REPORT_SHA256 = (
    "c33baeb33c2ac8ad0cb73e933ea0187ed23ef518eb81b42eaa6a859d1a2a4bdf"
)


def _store():
    dates = [
        "2023-12-11", "2023-12-18", "2023-12-25", "2024-01-01",
        "2024-01-08", "2024-01-15", "2024-01-22", "2024-01-29",
    ]
    loads = ["100", "102", "104", "106", "108", "110", "112", "114"]
    rows = [
        {"Date": day, "Exercise": "Safety Squat Bar", "Weight_Used": load,
         "RIR": "2", "Reps_Done": "5"}
        for day, load in zip(dates, loads, strict=True)
    ]
    training = make_training(rows)
    readiness = make_readiness([{}])
    store = db.Store(":memory:")
    importer.import_export(
        store.connection, training, readiness,
        training_sha256=importer.sha256_frame(training),
        readiness_sha256=importer.sha256_frame(readiness),
    )
    repositories.append_athlete_profile(
        store.connection, effective_from="2023-12-01",
        sessions_per_week_target=3,
    )
    return store


def test_prospective_report_is_unchanged_since_the_afc_baseline():
    store = _store()
    try:
        report = prospective.report(store.connection, weeks=8, on_date="2024-03-01")
    finally:
        store.close()
    canonical = json.dumps(report, sort_keys=True, separators=(",", ":"), default=str)
    assert hashlib.sha256(canonical.encode("utf-8")).hexdigest() == PROSPECTIVE_REPORT_SHA256


def test_prospective_does_not_consume_the_workout_summary():
    text = (ROOT / "strength_coach" / "features" / "prospective.py").read_text(
        encoding="utf-8"
    )
    assert "workout.summary" not in text
    assert "workout.summary(" not in text

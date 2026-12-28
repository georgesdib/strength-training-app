"""One pass over the exercise-catalogue fan-out: no id may leave a list behind.

An exercise id lives in a dozen hand-authored places (collections, tax, inference, load
basis, demands, docs). tools/catalogue.py knows them all and names the missing key; this test
is the gate, so a new id fails here rather than in a golden test three steps later.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import build_catalogue  # noqa: E402
import catalogue  # noqa: E402


def test_the_catalogue_has_no_fan_out_drift() -> None:
    found = catalogue.problems()
    assert not found, (
        "catalogue drift (each line names the file and the key):\n  "
        + "\n  ".join(found)
        + "\n\nGenerated parts: ./check.sh docs. Hand-authored parts need an edit."
    )


def test_the_cli_agrees_with_the_library() -> None:
    completed = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "catalogue.py")],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_the_generated_files_are_current() -> None:
    stale = build_catalogue.check()
    assert not stale, (
        "generated catalogue files are stale:\n  " + "\n  ".join(stale)
        + "\n\nrun: ./check.sh docs (or python tools/build_catalogue.py --write)"
    )


def test_hinge_collections_reach_offline_candidates_and_rdl_has_a_route() -> None:
    """Offline substitution candidates come from collection membership."""
    import yaml

    catalogue = yaml.safe_load((ROOT / "config/catalogue.v1.yaml").read_text())
    collections = catalogue["collections"]
    assert collections["hinge_main"] == {"role": "primary", "patterns": ["hinge"]}
    from strength_coach.utils import exercise_collections

    derived = exercise_collections.load_collections()
    assert {"trap_bar_deadlift", "sumo_deadlift", "conventional_deadlift"} <= set(
        derived.members("hinge_main")
    )
    assert "rdl" in derived.members("accessory_hinge_unilateral")
    assert set(derived.members("hinge_support")) == {
        "sumo_deadlift", "trap_bar_deadlift",
    }
    # No slot-keyed duplicate mappings remain.
    assert "slots" not in catalogue and "pools" not in catalogue
    resolver = yaml.safe_load(
        (ROOT / "config/template-resolver.v1.yaml").read_text()
    )
    for key in ("allowed_patterns", "allowed_families", "slot_pools"):
        assert key not in resolver

    tax = yaml.safe_load((ROOT / "config/selection-tax.v1.yaml").read_text())
    entries = tax["exercises"]
    assert entries["rdl"] == {"axial": 2, "systemic": 2, "skill": 2, "rom": 2}
    assert entries["conventional_deadlift"] == {
        "axial": 3, "systemic": 3, "skill": 3, "rom": 3,
    }
    assert entries["trap_bar_deadlift"] == {
        "axial": 2, "systemic": 3, "skill": 2, "rom": 2,
    }
    assert entries["sumo_deadlift"] == {"axial": 3, "systemic": 3, "skill": 3, "rom": 2}

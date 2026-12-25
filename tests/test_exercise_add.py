"""Adding one exercise across the taxonomy and the selection-catalogue source."""

from __future__ import annotations

import json
import shutil

import pytest
import yaml

from strength_coach.store import exercise_add
from strength_coach.utils import exercises, paths


@pytest.fixture(autouse=True)
def _isolate_taxonomy_cache():
    exercises.reload_taxonomy()
    yield
    exercises.reload_taxonomy()


def _root(tmp_path, monkeypatch):
    taxonomy = paths.taxonomy_yaml()
    catalogue = paths.config_dir("catalogue.v1.yaml")
    monkeypatch.setattr(paths, "repo_root", lambda: tmp_path)
    cfg = tmp_path / "config"
    (cfg / "exercises").mkdir(parents=True)
    shutil.copy(taxonomy, cfg / "exercises/taxonomy.v1.yaml")
    shutil.copy(catalogue, cfg / "catalogue.v1.yaml")
    exercises.reload_taxonomy()
    return tmp_path


PROPS = {
    "display": "Added Row",
    "log_names": ["Added Row"],
    "pattern": "horizontal_pull",
    "primary_muscles": ["lats"],
    "loadable": True,
}
TAX = {"axial": 1, "systemic": 2, "skill": 2, "rom": 2}


def test_add_updates_taxonomy_catalogue_and_inference(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    result = exercise_add.add(
        "added_row", PROPS, tax=TAX, pools={"accessory_row": 2},
        load_basis="dumbbell", inference=["hinge_support_lifts"],
    )
    assert any(row["id"] == "added_row" for row in result["entities"])
    catalogue = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    assert catalogue["pools"]["accessory_row"][1] == "added_row"
    assert catalogue["tax"]["added_row"] == TAX
    assert catalogue["load_basis"]["dumbbell"][-1] == "added_row"
    assert "added_row" in catalogue["inference"]["hinge_support_lifts"]
    assert "# Single reviewable source" in catalogue_path.read_text(encoding="utf-8")
    taxonomy = yaml.safe_load((tmp_path / "config/exercises/taxonomy.v1.yaml").read_text())
    assert taxonomy["entities"]["added_row"]["pattern"] == "horizontal_pull"


def test_pool_needs_tax_and_bad_position_writes_nothing(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    taxonomy_path = tmp_path / "config/exercises/taxonomy.v1.yaml"
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    taxonomy_before = taxonomy_path.read_text(encoding="utf-8")
    catalogue_before = catalogue_path.read_text(encoding="utf-8")

    with pytest.raises(ValueError, match="tax ordinals are required"):
        exercise_add.add("added_row", PROPS, pools={"accessory_row": None})
    with pytest.raises(ValueError, match="position must be between"):
        exercise_add.add(
            "added_row", PROPS, tax=TAX, pools={"accessory_row": 9999},
        )
    assert taxonomy_path.read_text(encoding="utf-8") == taxonomy_before
    assert catalogue_path.read_text(encoding="utf-8") == catalogue_before
    assert "added_row" not in exercises.taxonomy().entities


def test_unknown_catalogue_names_are_refused(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="unknown candidate pool"):
        exercise_add.add("added_row", PROPS, tax=TAX, pools={"no_such_pool": None})
    with pytest.raises(ValueError, match="unknown load_basis"):
        exercise_add.add("added_row", PROPS, tax=TAX, load_basis="no_such_basis")
    with pytest.raises(ValueError, match="unknown inference"):
        exercise_add.add("added_row", PROPS, tax=TAX, inference=["no_such_list"])


def test_existing_id_is_refused(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="already exists"):
        exercise_add.add("ssb_squat", PROPS, tax=TAX)


def test_regenerate_failure_rolls_both_files_back(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    taxonomy_path = tmp_path / "config/exercises/taxonomy.v1.yaml"
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    taxonomy_before = taxonomy_path.read_text(encoding="utf-8")
    catalogue_before = catalogue_path.read_text(encoding="utf-8")
    monkeypatch.setattr(exercise_add, "_refresh_outputs", lambda: ["forced failure"])
    with pytest.raises(ValueError, match="catalogue check failed"):
        exercise_add.add(
            "added_row", PROPS, tax=TAX, pools={"accessory_row": None},
            regenerate=True,
        )
    assert taxonomy_path.read_text(encoding="utf-8") == taxonomy_before
    assert catalogue_path.read_text(encoding="utf-8") == catalogue_before
    assert "added_row" not in exercises.taxonomy().entities


def test_choices_expose_pools_and_lists(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    values = exercise_add.choices()
    assert "accessory_row" in values["pools"]
    assert "squat_main" in values["pools"]
    assert "dumbbell" in values["load_basis"]
    assert "hinge_support_lifts" in values["inference"]
    assert values["tax_axes"] == ["axial", "systemic", "skill", "rom"]


def test_cli_exercise_add_writes_taxonomy_and_catalogue(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    monkeypatch.setattr(exercise_add, "_refresh_outputs", lambda: [])
    from strength_coach import cli

    code = cli.main([
        "exercise", "add", "--id", "cli_added_row", "--json", json.dumps(PROPS),
        "--tax", json.dumps(TAX), "--pool", "accessory_row:3",
        "--load-basis", "dumbbell", "--inference", "hinge_support_lifts",
    ])
    assert code == 0
    source = yaml.safe_load(
        (tmp_path / "config/catalogue.v1.yaml").read_text(encoding="utf-8")
    )
    assert source["pools"]["accessory_row"][2] == "cli_added_row"
    assert source["tax"]["cli_added_row"] == TAX

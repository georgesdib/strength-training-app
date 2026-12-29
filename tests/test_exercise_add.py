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
    patterns = paths.config_dir("patterns.v1.yaml")
    templates = paths.config_dir("templates/session-types.v1.yaml")
    exceptions = paths.config_dir("catalogue-exceptions.yaml")
    monkeypatch.setattr(paths, "repo_root", lambda: tmp_path)
    cfg = tmp_path / "config"
    (cfg / "exercises").mkdir(parents=True)
    shutil.copy(taxonomy, cfg / "exercises/taxonomy.v1.yaml")
    shutil.copy(catalogue, cfg / "catalogue.v1.yaml")
    shutil.copy(patterns, cfg / "patterns.v1.yaml")
    (cfg / "templates").mkdir(parents=True, exist_ok=True)
    shutil.copy(templates, cfg / "templates/session-types.v1.yaml")
    if exceptions.exists():
        shutil.copy(exceptions, cfg / "catalogue-exceptions.yaml")
    exercises.reload_taxonomy()
    return tmp_path


PROPS = {
    "display": "Added Row",
    "log_names": ["Added Row"],
    "pattern": "horizontal_pull",
    "session_roles": ["accessory"],
    "primary_muscles": ["lats"],
    "loadable": True,
}
TAX = {"axial": 1, "systemic": 2, "skill": 2, "rom": 2}


def test_add_updates_taxonomy_catalogue_and_inference(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    result = exercise_add.add(
        "added_row", PROPS, tax=TAX,
        load_basis="dumbbell", inference=["hinge_support_lifts"],
    )
    assert any(row["id"] == "added_row" for row in result["entities"])
    catalogue = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    assert catalogue["collections"]["accessory_row"] == {
        "role": "accessory", "patterns": ["horizontal_pull", "rear_delt_pull"],
    }
    assert "added_row" in exercise_add.choices()["collection_members"]["accessory_row"]
    assert catalogue["tax"]["added_row"] == TAX
    assert catalogue["load_basis"]["dumbbell"][-1] == "added_row"
    assert "added_row" in catalogue["inference"]["hinge_support_lifts"]
    assert "# Single reviewable source" in catalogue_path.read_text(encoding="utf-8")
    taxonomy = yaml.safe_load((tmp_path / "config/exercises/taxonomy.v1.yaml").read_text())
    assert taxonomy["entities"]["added_row"]["pattern"] == "horizontal_pull"


def test_derived_membership_needs_tax_and_writes_nothing(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    taxonomy_path = tmp_path / "config/exercises/taxonomy.v1.yaml"
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    taxonomy_before = taxonomy_path.read_text(encoding="utf-8")
    catalogue_before = catalogue_path.read_text(encoding="utf-8")

    with pytest.raises(ValueError, match="tax ordinals are required"):
        exercise_add.add("added_row", PROPS)
    assert taxonomy_path.read_text(encoding="utf-8") == taxonomy_before
    assert catalogue_path.read_text(encoding="utf-8") == catalogue_before
    assert "added_row" not in exercises.taxonomy().entities


def test_unknown_catalogue_names_are_refused(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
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
        exercise_add.add("added_row", PROPS, tax=TAX, regenerate=True)
    assert taxonomy_path.read_text(encoding="utf-8") == taxonomy_before
    assert catalogue_path.read_text(encoding="utf-8") == catalogue_before
    assert "added_row" not in exercises.taxonomy().entities


def test_choices_expose_collections_and_lists(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    values = exercise_add.choices()
    assert "accessory_row" in values["collections"]
    assert "squat_main" in values["collections"]
    assert values["collection_usage"]["squat_main"] == ["squat/squat_main"]
    assert values["collection_roles"]["squat_main"] == "primary"
    assert values["collection_patterns"]["squat_main"] == ["squat"]
    assert values["collection_patterns"]["accessory_row"] == [
        "horizontal_pull", "rear_delt_pull",
    ]
    assert any(entry["class"] == "B" for entry in values["comparability_pairs"])
    assert "ssb_squat" in values["collection_members"]["squat_main"]
    assert "barbell_curl" in values["collection_members"]["accessory_arms"]
    assert "dumbbell" in values["load_basis"]
    assert "hinge_support_lifts" in values["inference"]
    assert values["tax_axes"] == ["axial", "systemic", "skill", "rom"]


def test_catalogue_rows_describe_existing_memberships(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    rows = exercise_add.catalogue_rows()
    assert rows["ssb_squat"]["load_basis"] == "safety_bar"
    assert rows["ssb_squat"]["tax"]["axial"] == 2
    pause_collections = {entry["collection"] for entry in rows["bench_press_pause"]["collections"]}
    assert pause_collections == {"bench_support", "bench_main"}


def test_update_moves_existing_catalogue_fields(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    exercise_add.update(
        "ssb_squat",
        {"pattern": "horizontal_pull", "session_roles": ["accessory"]},
        tax={"axial": 3, "systemic": 3, "skill": 3, "rom": 3},
        load_basis="dumbbell",
    )
    source = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    assert source["tax"]["ssb_squat"] == {
        "axial": 3, "systemic": 3, "skill": 3, "rom": 3,
    }
    members = exercise_add.choices()["collection_members"]
    assert "ssb_squat" not in members["squat_main"]
    assert "ssb_squat" in members["accessory_row"]
    assert "ssb_squat" not in source["load_basis"]["safety_bar"]
    assert source["load_basis"]["dumbbell"][-1] == "ssb_squat"


def test_update_can_clear_memberships_without_touching_unmentioned_fields(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    before = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    exercise_add.update("ssb_squat", {"session_roles": []})
    middle = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    members = exercise_add.choices()["collection_members"]
    assert all("ssb_squat" not in ids for ids in members.values())
    assert middle["tax"] == before["tax"]
    assert middle["load_basis"] == before["load_basis"]
    exercise_add.update("ssb_squat", {}, tax=None, load_basis=None)
    after = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    assert "ssb_squat" not in after["tax"]
    assert all("ssb_squat" not in ids for ids in after["load_basis"].values())


def test_update_refuses_unknown_existing_id(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="unknown exercise id"):
        exercise_add.update("missing_lift", {}, tax=TAX)


def test_update_failure_rolls_both_files_back(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    taxonomy_path = tmp_path / "config/exercises/taxonomy.v1.yaml"
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    taxonomy_before = taxonomy_path.read_text(encoding="utf-8")
    catalogue_before = catalogue_path.read_text(encoding="utf-8")
    monkeypatch.setattr(exercise_add, "_refresh_outputs", lambda: ["forced failure"])
    with pytest.raises(ValueError, match="catalogue check failed"):
        exercise_add.update(
            "ssb_squat",
            {"pattern": "horizontal_pull", "session_roles": ["accessory"]},
            tax=TAX, regenerate=True,
        )
    assert taxonomy_path.read_text(encoding="utf-8") == taxonomy_before
    assert catalogue_path.read_text(encoding="utf-8") == catalogue_before


def test_adding_tax_removes_the_stale_missing_tax_exception(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    exception_path = tmp_path / "config/catalogue-exceptions.yaml"
    before = yaml.safe_load(exception_path.read_text(encoding="utf-8"))
    assert "nordic_curl" in before["missing_tax"]
    exercise_add.update(
        "nordic_curl", {}, tax={"axial": 1, "systemic": 1, "skill": 1, "rom": 1},
    )
    catalogue = yaml.safe_load(
        (tmp_path / "config/catalogue.v1.yaml").read_text(encoding="utf-8")
    )
    assert catalogue["tax"]["nordic_curl"]["axial"] == 1
    exceptions = yaml.safe_load(exception_path.read_text(encoding="utf-8"))
    assert "nordic_curl" not in exceptions["missing_tax"]
    # Removing the last entry must leave a mapping, not a bare header
    # that YAML would parse as None.
    assert isinstance(exceptions["missing_tax"], dict)


def test_cli_exercise_add_writes_taxonomy_and_catalogue(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    monkeypatch.setattr(exercise_add, "_refresh_outputs", lambda: [])
    from strength_coach import cli

    code = cli.main([
        "exercise", "add", "--id", "cli_added_row", "--json", json.dumps(PROPS),
        "--tax", json.dumps(TAX),
        "--load-basis", "dumbbell", "--inference", "hinge_support_lifts",
    ])
    assert code == 0
    source = yaml.safe_load(
        (tmp_path / "config/catalogue.v1.yaml").read_text(encoding="utf-8")
    )
    assert "cli_added_row" in exercise_add.choices()["collection_members"]["accessory_row"]
    assert source["tax"]["cli_added_row"] == TAX


def test_update_replaces_inference_membership(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    before = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    assert "ssb_squat" in before["inference"]["squat_lifts"]

    exercise_add.update("ssb_squat", {}, inference=["bench_lifts"])
    after = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    assert "ssb_squat" in after["inference"]["bench_lifts"]
    assert "ssb_squat" not in after["inference"]["squat_lifts"]

    exercise_add.update("ssb_squat", {}, inference=[])
    cleared = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    assert all(
        "ssb_squat" not in values
        for values in cleared["inference"].values()
        if isinstance(values, list)
    )


def test_update_refuses_an_invalid_inference_value(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    before = catalogue_path.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="unknown inference"):
        exercise_add.update("ssb_squat", {}, inference=["no_such_list"])
    with pytest.raises(ValueError, match="inference must be a list"):
        exercise_add.update("ssb_squat", {}, inference="bench_lifts")
    assert catalogue_path.read_text(encoding="utf-8") == before


def test_update_derives_multiple_collection_memberships(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    exercise_add.update(
        "ssb_squat",
        {"pattern": "horizontal_push", "session_roles": ["primary", "support"]},
    )
    members = exercise_add.choices()["collection_members"]
    assert "ssb_squat" in members["bench_main"]
    assert "ssb_squat" in members["bench_support"]
    assert "ssb_squat" not in members["squat_main"]


def test_membership_changes_only_through_pattern_and_roles(tmp_path, monkeypatch):
    """Removing the session roles removes derived membership; nothing is listed."""
    _root(tmp_path, monkeypatch)
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    before = catalogue_path.read_text(encoding="utf-8")
    exercise_add.update("ssb_squat", {"session_roles": []})
    assert catalogue_path.read_text(encoding="utf-8") == before
    members = exercise_add.choices()["collection_members"]
    assert "ssb_squat" not in members["squat_main"]


def test_comparability_pair_can_be_added_moved_and_removed(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    exercise_add.set_comparability_pair("B", "bench_press", "floor_press")
    pairs = exercise_add.comparability_pairs()
    assert {"class": "B", "pair": ["bench_press", "floor_press"]} in pairs

    exercise_add.set_comparability_pair("C", "bench_press", "floor_press")
    pairs = exercise_add.comparability_pairs()
    assert {"class": "C", "pair": ["bench_press", "floor_press"]} in pairs
    assert not any(
        entry["class"] == "B"
        and set(entry["pair"]) == {"bench_press", "floor_press"}
        for entry in pairs
    )

    exercise_add.set_comparability_pair("C", "bench_press", "floor_press", remove=True)
    pairs = exercise_add.comparability_pairs()
    assert not any(
        set(entry["pair"]) == {"bench_press", "floor_press"} for entry in pairs
    )
    assert yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))["inference"]


def test_comparability_pair_refuses_bad_names_and_classes(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    before = catalogue_path.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="class must be A, B or C"):
        exercise_add.set_comparability_pair("D", "bench_press", "floor_press")
    with pytest.raises(ValueError, match="two different exercise ids"):
        exercise_add.set_comparability_pair("B", "bench_press", "bench_press")
    with pytest.raises(ValueError, match="unknown exercise id"):
        exercise_add.set_comparability_pair("B", "bench_press", "not_a_lift")
    assert catalogue_path.read_text(encoding="utf-8") == before


def test_catalogue_edit_rolls_back_when_regeneration_fails(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    before = catalogue_path.read_text(encoding="utf-8")
    monkeypatch.setattr(exercise_add, "_refresh_outputs", lambda: ["forced failure"])
    with pytest.raises(ValueError, match="catalogue check failed"):
        exercise_add.set_comparability_pair(
            "B", "bench_press", "floor_press", regenerate=True,
        )
    assert catalogue_path.read_text(encoding="utf-8") == before


def test_cli_exercise_edit_writes_catalogue_and_can_clear_it(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    monkeypatch.setattr(exercise_add, "_refresh_outputs", lambda: [])
    from strength_coach import cli

    code = cli.main([
        "exercise", "edit", "--id", "ssb_squat",
        "--json", json.dumps(
            {"pattern": "horizontal_pull", "session_roles": ["accessory"]}
        ),
        "--tax", json.dumps(TAX),
        "--load-basis", "dumbbell", "--inference", "bench_lifts",
    ])
    assert code == 0
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    source = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    assert source["tax"]["ssb_squat"] == TAX
    members = exercise_add.choices()["collection_members"]
    assert "ssb_squat" in members["accessory_row"]
    assert "ssb_squat" not in members["squat_main"]
    assert source["load_basis"]["dumbbell"][-1] == "ssb_squat"
    assert "ssb_squat" in source["inference"]["bench_lifts"]

    code = cli.main([
        "exercise", "edit", "--id", "ssb_squat",
        "--json", json.dumps({"session_roles": []}),
        "--clear-tax", "--clear-load-basis",
        "--clear-inference",
    ])
    assert code == 0
    source = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    assert "ssb_squat" not in source["tax"]
    members = exercise_add.choices()["collection_members"]
    assert all("ssb_squat" not in ids for ids in members.values())
    assert all("ssb_squat" not in values for values in source["load_basis"].values())
    assert all(
        "ssb_squat" not in values
        for values in source["inference"].values()
        if isinstance(values, list)
    )




def test_emptying_a_collection_is_rejected_before_writing(tmp_path, monkeypatch) -> None:
    _root(tmp_path, monkeypatch)
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    catalogue_path.write_text(
        'schema_version: "2.0.0"\ncollections:\n'
        "  solo:\n    role: accessory\n    patterns: [carry]\n"
        "  other:\n    role: accessory\n    patterns: [core_anti_extension]\ntax: {}\n",
        encoding="utf-8",
    )
    before = catalogue_path.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="match no exercise"):
        exercise_add.update("carry", {"session_roles": []})
    assert catalogue_path.read_text(encoding="utf-8") == before

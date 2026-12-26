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
    exceptions = paths.config_dir("catalogue-exceptions.yaml")
    monkeypatch.setattr(paths, "repo_root", lambda: tmp_path)
    cfg = tmp_path / "config"
    (cfg / "exercises").mkdir(parents=True)
    shutil.copy(taxonomy, cfg / "exercises/taxonomy.v1.yaml")
    shutil.copy(catalogue, cfg / "catalogue.v1.yaml")
    shutil.copy(patterns, cfg / "patterns.v1.yaml")
    if exceptions.exists():
        shutil.copy(exceptions, cfg / "catalogue-exceptions.yaml")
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
    assert catalogue["pools"]["accessory_row"]["exercises"][1] == "added_row"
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
    assert any(
        entry["session"] == "squat" and entry["slot"] == "squat_main"
        for entry in values["slots"]
    )
    assert any(entry["class"] == "B" for entry in values["comparability_pairs"])
    assert "squat" in values["slot_sessions"]
    assert "ssb_squat" in values["pool_members"]["squat_main"]
    assert values["pool_members"]["accessory_arms"] == []
    assert "barbell_curl" in values["pool_expanded"]["accessory_arms"]
    assert values["pool_expanded"]["squat_main"][: len(values["pool_members"]["squat_main"])] == \
        values["pool_members"]["squat_main"]
    assert "dumbbell" in values["load_basis"]
    assert "hinge_support_lifts" in values["inference"]
    assert values["tax_axes"] == ["axial", "systemic", "skill", "rom"]


def test_catalogue_rows_describe_existing_memberships(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    rows = exercise_add.catalogue_rows()
    assert rows["ssb_squat"]["load_basis"] == "safety_bar"
    assert rows["ssb_squat"]["tax"]["axial"] == 2
    pause_pools = {entry["pool"] for entry in rows["bench_press_pause"]["pools"]}
    assert pause_pools == {"bench_support", "bench_main"}


def test_update_moves_existing_catalogue_fields(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    exercise_add.update(
        "ssb_squat", {},
        tax={"axial": 3, "systemic": 3, "skill": 3, "rom": 3},
        pools={"accessory_row": 1},
        load_basis="dumbbell",
    )
    source = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    assert source["tax"]["ssb_squat"] == {
        "axial": 3, "systemic": 3, "skill": 3, "rom": 3,
    }
    assert "ssb_squat" not in source["pools"]["squat_main"]["exercises"]
    assert source["pools"]["accessory_row"]["exercises"][0] == "ssb_squat"
    assert "ssb_squat" not in source["load_basis"]["safety_bar"]
    assert source["load_basis"]["dumbbell"][-1] == "ssb_squat"


def test_update_can_clear_memberships_without_touching_unmentioned_fields(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    before = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    exercise_add.update("ssb_squat", {}, pools={})
    middle = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    assert all("ssb_squat" not in pool.get("exercises", []) for pool in middle["pools"].values())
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
            "ssb_squat", {}, pools={"accessory_row": None}, regenerate=True,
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
    assert source["pools"]["accessory_row"]["exercises"][2] == "cli_added_row"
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


def test_update_replaces_multiple_pool_memberships(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    exercise_add.update(
        "ssb_squat", {},
        pools={"accessory_row": 1, "accessory_vertical_press": None},
    )
    source = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    assert source["pools"]["accessory_row"]["exercises"][0] == "ssb_squat"
    assert "ssb_squat" in source["pools"]["accessory_vertical_press"]["exercises"]
    assert "ssb_squat" not in source["pools"]["squat_main"]["exercises"]


def test_pool_order_permutes_existing_members(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    current = list(exercise_add.choices()["pool_members"]["squat_main"])
    reordered = list(reversed(current))
    exercise_add.set_pool_order("squat_main", reordered)
    source = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    assert source["pools"]["squat_main"]["exercises"] == reordered


def test_pool_order_refuses_invalid_requests_and_keeps_source(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    before = catalogue_path.read_text(encoding="utf-8")
    current = list(exercise_add.choices()["pool_members"]["squat_main"])
    with pytest.raises(ValueError, match="unknown candidate pool"):
        exercise_add.set_pool_order("no_such_pool", current)
    with pytest.raises(ValueError, match="same exercises"):
        exercise_add.set_pool_order("squat_main", current[:-1])
    with pytest.raises(ValueError, match="must not repeat"):
        exercise_add.set_pool_order("squat_main", current + [current[0]])
    with pytest.raises(ValueError, match="members must be a list"):
        exercise_add.set_pool_order("squat_main", "ssb_squat")
    assert catalogue_path.read_text(encoding="utf-8") == before


def test_pool_order_rolls_back_when_regeneration_fails(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    before = catalogue_path.read_text(encoding="utf-8")
    current = list(exercise_add.choices()["pool_members"]["squat_main"])
    monkeypatch.setattr(exercise_add, "_refresh_outputs", lambda: ["forced failure"])
    with pytest.raises(ValueError, match="catalogue check failed"):
        exercise_add.set_pool_order(
            "squat_main", list(reversed(current)), regenerate=True,
        )
    assert catalogue_path.read_text(encoding="utf-8") == before


def test_slot_mapping_can_be_changed_added_and_removed(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    exercise_add.set_slot_pool("squat", "squat_main", "bench_main")
    source = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    assert source["slots"]["squat"]["squat_main"] == "bench_main"

    exercise_add.set_slot_pool("squat", "new_slot", "bench_main")
    source = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    assert source["slots"]["squat"]["new_slot"] == "bench_main"

    exercise_add.set_slot_pool("squat", "squat_main", None)
    source = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    assert "squat_main" not in source["slots"]["squat"]


def test_slot_mapping_removing_the_last_entry_keeps_an_empty_mapping(
    tmp_path, monkeypatch,
):
    _root(tmp_path, monkeypatch)
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    catalogue_path.write_text(
        "pools:\n  squat_main:\n    exercises: [ssb_squat]\n"
        "slots:\n  squat:\n    squat_main: squat_main\n"
        "tax: {}\n",
        encoding="utf-8",
    )
    exercise_add.set_slot_pool("squat", "squat_main", None)
    source = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    assert source["slots"]["squat"] == {}
    assert "  squat: {}" in catalogue_path.read_text(encoding="utf-8")


def test_slot_mapping_refuses_unknown_names_and_keeps_the_source(
    tmp_path, monkeypatch,
):
    _root(tmp_path, monkeypatch)
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    before = catalogue_path.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="unknown session type"):
        exercise_add.set_slot_pool("not_a_session", "squat_main", "bench_main")
    with pytest.raises(ValueError, match="slot must be lower snake case"):
        exercise_add.set_slot_pool("squat", "bad slot", "bench_main")
    with pytest.raises(ValueError, match="unknown candidate pool"):
        exercise_add.set_slot_pool("squat", "squat_main", "no_such_pool")
    assert catalogue_path.read_text(encoding="utf-8") == before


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
        exercise_add.set_slot_pool(
            "squat", "squat_main", "bench_main", regenerate=True,
        )
    assert catalogue_path.read_text(encoding="utf-8") == before


def test_cli_exercise_edit_writes_catalogue_and_can_clear_it(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    monkeypatch.setattr(exercise_add, "_refresh_outputs", lambda: [])
    from strength_coach import cli

    code = cli.main([
        "exercise", "edit", "--id", "ssb_squat", "--json", "{}",
        "--tax", json.dumps(TAX), "--pool", "accessory_row:1",
        "--load-basis", "dumbbell", "--inference", "bench_lifts",
    ])
    assert code == 0
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    source = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    assert source["tax"]["ssb_squat"] == TAX
    assert source["pools"]["accessory_row"]["exercises"][0] == "ssb_squat"
    assert "ssb_squat" not in source["pools"]["squat_main"]["exercises"]
    assert source["load_basis"]["dumbbell"][-1] == "ssb_squat"
    assert "ssb_squat" in source["inference"]["bench_lifts"]

    code = cli.main([
        "exercise", "edit", "--id", "ssb_squat",
        "--clear-tax", "--clear-pools", "--clear-load-basis",
        "--clear-inference",
    ])
    assert code == 0
    source = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    assert "ssb_squat" not in source["tax"]
    assert all("ssb_squat" not in pool.get("exercises", []) for pool in source["pools"].values())
    assert all("ssb_squat" not in values for values in source["load_basis"].values())
    assert all(
        "ssb_squat" not in values
        for values in source["inference"].values()
        if isinstance(values, list)
    )


_INLINE_POOLS_CATALOGUE = """schema_version: 1.0.0
pools:
  inline:
    exercises: [ab_wheel, hanging_leg_raise]
  family_only:
    families: [arms]
  next_pool:
    exercises: [carry]
  solo:
    exercises: [plank]
slots: {}
tax:
"""


def test_pool_edits_handle_inline_lists_and_family_only_pools(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"

    catalogue_path.write_text(_INLINE_POOLS_CATALOGUE, encoding="utf-8")
    exercise_add.set_pool_order("inline", ["hanging_leg_raise", "ab_wheel"])
    source = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    assert source["pools"]["inline"]["exercises"] == [
        "hanging_leg_raise", "ab_wheel",
    ]

    catalogue_path.write_text(_INLINE_POOLS_CATALOGUE, encoding="utf-8")
    exercise_add.update("ab_wheel", {}, pools={})
    source = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    assert source["pools"]["inline"]["exercises"] == ["hanging_leg_raise"]
    assert source["pools"]["next_pool"]["exercises"] == ["carry"]

    catalogue_path.write_text(_INLINE_POOLS_CATALOGUE, encoding="utf-8")
    exercise_add.add("new_row", PROPS, tax=TAX, pools={"family_only": None})
    source = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    assert source["pools"]["family_only"]["exercises"] == ["new_row"]
    assert source["pools"]["family_only"]["families"] == ["arms"]
    assert source["pools"]["next_pool"]["exercises"] == ["carry"]


@pytest.mark.parametrize(
    "solo",
    [
        "  solo:\n    exercises: [carry]\n",
        "  solo:\n    exercises:\n    - carry\n",
    ],
)
def test_removing_last_pool_member_is_rejected_before_writing(
    tmp_path, monkeypatch, solo: str,
) -> None:
    _root(tmp_path, monkeypatch)
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    catalogue_path.write_text(
        "schema_version: 1.0.0\npools:\n" + solo
        + "  other:\n    exercises: [ab_wheel]\nslots: {}\ntax: {}\n",
        encoding="utf-8",
    )
    before = catalogue_path.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="solo.*needs exercises and/or families"):
        exercise_add.update("carry", {}, pools={})
    assert catalogue_path.read_text(encoding="utf-8") == before

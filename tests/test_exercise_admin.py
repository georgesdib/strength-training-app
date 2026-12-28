"""Exercise-catalogue edits: direct taxonomy edit, validation, comment preservation."""

from __future__ import annotations

import pytest
import yaml

from strength_coach.store import exercise_admin
from strength_coach.utils import exercises, paths


@pytest.fixture(autouse=True)
def _isolate_taxonomy_cache():
    """Do not let a temporary taxonomy leak into the next test in this xdist worker."""
    exercises.reload_taxonomy()
    yield
    exercises.reload_taxonomy()


def _root(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "repo_root", lambda: tmp_path)
    cfg = tmp_path / "config" / "exercises"
    cfg.mkdir(parents=True)
    (cfg / "taxonomy.v1.yaml").write_text(yaml.safe_dump({
        "schema_version": "1.0.0",
        "entities": {
            "base_lift": {
                "display": "Base Lift",
                "log_names": ["Base Lift"],
                "pattern": "squat",
                "primary_muscles": ["quadriceps"],
                "loadable": True,
            },
            "hinge_lift": {
                "display": "Hinge Lift",
                "log_names": ["Hinge Lift"],
                "pattern": "hinge",
                "primary_muscles": ["hamstrings"],
                "loadable": True,
            },
            "1_arm_row": {
                "display": "1 Arm Row",
                "log_names": ["1 Arm Row"],
                "pattern": "horizontal_pull",
                "primary_muscles": ["lats"],
                "primary_compound": True,
                "loadable": True,
            },
        },
    }))
    exercises.reload_taxonomy()
    return tmp_path


def test_edit_base_entity_is_written_directly_to_the_taxonomy(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    path = tmp_path / "config/exercises/taxonomy.v1.yaml"
    text = path.read_text()
    text = text.replace("  base_lift:\n", "  # keep this entity comment\n  base_lift:\n", 1)
    text = text.replace(
        "    pattern: squat\n", "    # keep this field comment\n    pattern: squat\n", 1
    )
    path.write_text(text)
    result = exercise_admin.save("base_lift", {"pattern": "hinge"})
    row = next(r for r in result["entities"] if r["id"] == "base_lift")
    assert row["source"] == "base"
    assert row["pattern"] == "hinge"
    assert row["props"]["display"] == "Base Lift"  # untouched fields are preserved
    saved = path.read_text()
    assert "# keep this entity comment" in saved
    assert "# keep this field comment" in saved
    base = yaml.safe_load(saved)
    assert base["entities"]["base_lift"]["pattern"] == "hinge"


def test_add_a_new_exercise_and_resolve_it(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    exercise_admin.save("new_lift", {
        "display": "New Lift",
        "log_names": ["New Lift"],
        "pattern": "squat",
        "primary_muscles": ["quadriceps"],
        "loadable": True,
    })
    tax = exercises.Taxonomy.load(
        tmp_path / "config/exercises/taxonomy.v1.yaml",
    )
    resolved = tax.resolve("New Lift")
    assert resolved.id == "new_lift"
    assert resolved.pattern == "squat"
    assert tax.resolve("Base Lift").id == "base_lift"


def test_an_unknown_pattern_is_refused(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="canonical taxonomy pattern"):
        exercise_admin.save("new_lift", {
            "display": "New Lift",
            "log_names": ["New Lift"],
            "pattern": "squattt",
        })


def test_an_unknown_muscle_is_refused(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="primary_muscles"):
        exercise_admin.save("new_lift", {
            "display": "New Lift",
            "log_names": ["New Lift"],
            "pattern": "squat",
            "primary_muscles": ["quadricep"],
        })


def test_a_new_vbt_family_is_allowed_but_must_be_a_slug(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    exercise_admin.save("new_lift", {
        "display": "New Lift",
        "log_names": ["New Lift"],
        "pattern": "squat",
        "vbt_family": "squat_variant_two",
    })
    with pytest.raises(ValueError, match="vbt_family"):
        exercise_admin.save("new_lift", {"vbt_family": "Squat Variant"})


def test_vbt_and_spinal_cost_can_be_cleared_and_spinal_cost_is_bounded(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    result = exercise_admin.save("new_lift", {
        "display": "New Lift", "log_names": ["New Lift"], "pattern": "squat",
        "vbt_family": "squat_variant_two", "spinal_cost": 2.5,
    })
    row = next(r for r in result["entities"] if r["id"] == "new_lift")
    assert row["props"]["vbt_family"] == "squat_variant_two"
    assert row["props"]["spinal_cost"] == 2.5

    cleared = exercise_admin.save("new_lift", {"vbt_family": None, "spinal_cost": None})
    row = next(r for r in cleared["entities"] if r["id"] == "new_lift")
    assert "vbt_family" not in row["props"]
    assert "spinal_cost" not in row["props"]

    with pytest.raises(ValueError, match="between 0 and 5"):
        exercise_admin.save("new_lift", {"spinal_cost": 5.5})
    with pytest.raises(ValueError, match="0.5 steps"):
        exercise_admin.save("new_lift", {"spinal_cost": 0.1})


def test_a_legacy_pattern_can_be_preserved_but_not_extended(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    # Simulate a record whose pattern predates the current taxonomy. Keeping it is allowed;
    # changing to another unknown value is not.
    base = yaml.safe_load((tmp_path / "config/exercises/taxonomy.v1.yaml").read_text())
    base["entities"]["legacy_lift"] = {
        "display": "Legacy Lift", "log_names": ["Legacy Lift"], "pattern": "old_pattern",
    }
    (tmp_path / "config/exercises/taxonomy.v1.yaml").write_text(yaml.safe_dump(base))
    exercises.reload_taxonomy()
    exercise_admin.save("legacy_lift", {"display": "Legacy Lift"})
    with pytest.raises(ValueError, match="canonical taxonomy pattern"):
        exercise_admin.save("legacy_lift", {"pattern": "another_unknown"})


def test_log_name_collisions_are_refused(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="already belongs"):
        exercise_admin.save("other", {
            "display": "Other",
            "log_names": ["Base Lift"],
            "pattern": "squat",
        })


def test_an_id_cannot_be_changed_or_invalid(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="id must"):
        exercise_admin.save("Bad Id", {
            "display": "Bad",
            "log_names": ["Bad"],
            "pattern": "squat",
        })


def test_a_digit_leading_id_can_be_edited_and_created(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    result = exercise_admin.save("1_arm_row", {"primary_compound": False})
    row = next(r for r in result["entities"] if r["id"] == "1_arm_row")
    assert row["props"]["primary_compound"] is False

    created = exercise_admin.save("2_arm_row", {
        "display": "2 Arm Row",
        "log_names": ["2 Arm Row"],
        "pattern": "horizontal_pull",
    })
    assert any(row["id"] == "2_arm_row" for row in created["entities"])


def test_catalogue_day_roles_are_derived_from_templates():
    rows = {row["id"]: row["props"].get("day_roles") for row in exercise_admin.catalog()["entities"]}
    assert rows["bench_press_narrow"] == [
        "squat", "hinge", "bench_squat", "bench_hinge",
    ]
    assert rows["bench_press_pause"] == ["squat", "hinge", "bench_squat", "bench_hinge"]
    assert rows["1_arm_row"] == ["squat", "hinge", "bench_squat", "bench_hinge"]  # accessory_row member


def test_session_roles_are_editable_and_validated(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    result = exercise_admin.save("base_lift", {"session_roles": ["support", "primary"]})
    row = next(r for r in result["entities"] if r["id"] == "base_lift")
    assert row["props"]["session_roles"] == ["primary", "support"]
    # main_lift / primary_compound remain separate editable facts.
    result = exercise_admin.save(
        "base_lift", {"main_lift": True, "primary_compound": True},
    )
    row = next(r for r in result["entities"] if r["id"] == "base_lift")
    assert row["props"]["main_lift"] is True
    assert row["props"]["primary_compound"] is True
    assert row["props"]["session_roles"] == ["primary", "support"]
    with pytest.raises(ValueError, match="session_roles may only contain"):
        exercise_admin.save("base_lift", {"session_roles": ["main"]})


def test_a_typo_property_is_refused_and_nothing_is_written(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    path = tmp_path / "config/exercises/taxonomy.v1.yaml"
    before = path.read_text()
    with pytest.raises(ValueError, match="unknown exercise property: primray_compound"):
        exercise_admin.save("base_lift", {"primray_compound": True})
    assert path.read_text() == before


def test_a_legacy_unknown_property_is_preserved_but_not_extended(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    base = yaml.safe_load((tmp_path / "config/exercises/taxonomy.v1.yaml").read_text())
    base["entities"]["base_lift"]["legacy_note"] = "kept"
    (tmp_path / "config/exercises/taxonomy.v1.yaml").write_text(yaml.safe_dump(base))
    exercises.reload_taxonomy()
    # The UI round-trips every stored property, so echoing the legacy key must work.
    result = exercise_admin.save("base_lift", {"legacy_note": "kept", "pattern": "hinge"})
    row = next(r for r in result["entities"] if r["id"] == "base_lift")
    assert row["props"]["legacy_note"] == "kept"
    with pytest.raises(ValueError, match="unknown exercise property: another_note"):
        exercise_admin.save("base_lift", {"another_note": "nope"})


@pytest.mark.parametrize("bad", ["flase", "nope", "true", 2, 1, None])
def test_a_non_boolean_boolean_is_refused(tmp_path, monkeypatch, bad):
    _root(tmp_path, monkeypatch)
    path = tmp_path / "config/exercises/taxonomy.v1.yaml"
    before = path.read_text()
    with pytest.raises(ValueError, match="primary_compound must be true or false"):
        exercise_admin.save("base_lift", {"primary_compound": bad})
    assert path.read_text() == before


def test_a_parsed_entity_mismatch_is_refused_before_writing(tmp_path, monkeypatch):
    _root(tmp_path, monkeypatch)
    path = tmp_path / "config/exercises/taxonomy.v1.yaml"
    before = path.read_text()
    real_replace = exercise_admin._replace_entity

    def corrupting_replace(text, entity_id, merged, base_entity):
        return real_replace(text, entity_id, merged, base_entity).replace(
            "pattern: hinge", "pattern: squat"
        )

    monkeypatch.setattr(exercise_admin, "_replace_entity", corrupting_replace)
    with pytest.raises(ValueError, match="did not produce the expected entity"):
        exercise_admin.save("base_lift", {"pattern": "hinge"})
    assert path.read_text() == before

"""One config-write lock over taxonomy/catalogue/template/generated-file writes (#67).

The web server is threaded and a background worker regenerates the catalogue/docs
files, so these writes must not interleave. The blocked-thread assertions hold the
lock in the test thread and require the operation under test to wait: the negative
check is a bounded `Event.wait`, so a correctly blocked thread is deterministic and
only a broken (unlocked) operation can finish inside the window.
"""

from __future__ import annotations

import os
import shutil
import stat
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from strength_coach.store import exercise_add, exercise_admin
from strength_coach.utils import config_write, exercises, paths
from strength_coach.web import server as web_server
from tools import build_catalogue

PROPS = {
    "display": "Added Row",
    "log_names": ["Added Row"],
    "pattern": "horizontal_pull",
    "primary_muscles": ["lats"],
    "loadable": True,
}
TAX = {"axial": 1, "systemic": 2, "skill": 2, "rom": 2}


@pytest.fixture(autouse=True)
def _isolate_taxonomy_cache():
    exercises.reload_taxonomy()
    yield
    exercises.reload_taxonomy()


def _assert_blocked_by_lock(operation: Callable[[], Any]) -> Any:
    """Run `operation` in a thread; it must wait for the lock, then complete."""
    started = threading.Event()
    done = threading.Event()
    outcome: dict[str, Any] = {}

    def run() -> None:
        started.set()
        try:
            outcome["result"] = operation()
        except BaseException as exc:
            outcome["error"] = exc
        finally:
            done.set()

    thread = threading.Thread(target=run, daemon=True)
    with config_write.CONFIG_WRITE_LOCK:
        thread.start()
        assert started.wait(timeout=5)
        assert not done.wait(timeout=0.25), "operation ran while the config-write lock was held"
    thread.join(timeout=10)
    assert done.is_set(), "operation did not finish after the lock was released"
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("result")


def _catalogue_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A tmp repo root holding copies of the real taxonomy and catalogue source."""
    taxonomy = paths.taxonomy_yaml()
    catalogue = paths.config_dir("catalogue.v1.yaml")
    monkeypatch.setattr(paths, "repo_root", lambda: tmp_path)
    cfg = tmp_path / "config"
    (cfg / "exercises").mkdir(parents=True)
    shutil.copy(taxonomy, cfg / "exercises/taxonomy.v1.yaml")
    shutil.copy(catalogue, cfg / "catalogue.v1.yaml")
    exercises.reload_taxonomy()
    return tmp_path


def _taxonomy_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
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
        },
    }))
    exercises.reload_taxonomy()
    return tmp_path


def test_exercise_save_waits_for_the_config_write_lock(tmp_path, monkeypatch):
    _taxonomy_root(tmp_path, monkeypatch)
    result = _assert_blocked_by_lock(
        lambda: exercise_admin.save("base_lift", {"display": "Base Lift Renamed"})
    )
    row = next(r for r in result["entities"] if r["id"] == "base_lift")
    assert row["display"] == "Base Lift Renamed"


def test_exercise_add_waits_for_the_config_write_lock(tmp_path, monkeypatch):
    _catalogue_root(tmp_path, monkeypatch)
    result = _assert_blocked_by_lock(lambda: exercise_add.add(
        "added_row", PROPS, tax=TAX, pools={"accessory_row": None},
    ))
    assert any(row["id"] == "added_row" for row in result["entities"])


def test_catalogue_slot_edit_waits_for_the_config_write_lock(tmp_path, monkeypatch):
    _catalogue_root(tmp_path, monkeypatch)
    _assert_blocked_by_lock(
        lambda: exercise_add.set_slot_pool("squat", "squat_main", "bench_main")
    )
    source = yaml.safe_load(
        (tmp_path / "config/catalogue.v1.yaml").read_text(encoding="utf-8")
    )
    assert source["slots"]["squat"]["squat_main"] == "bench_main"


def test_comparability_edit_waits_for_the_config_write_lock(tmp_path, monkeypatch):
    _catalogue_root(tmp_path, monkeypatch)
    _assert_blocked_by_lock(
        lambda: exercise_add.set_comparability_pair(
            "B", "bench_press", "floor_press",
        )
    )
    assert any(
        entry["pair"] == ["bench_press", "floor_press"]
        for entry in exercise_add.comparability_pairs()
    )


def test_pool_order_edit_waits_for_the_config_write_lock(tmp_path, monkeypatch):
    _catalogue_root(tmp_path, monkeypatch)
    current = list(exercise_add.choices()["pool_members"]["squat_main"])
    _assert_blocked_by_lock(
        lambda: exercise_add.set_pool_order("squat_main", list(reversed(current)))
    )
    source = yaml.safe_load(
        (tmp_path / "config/catalogue.v1.yaml").read_text(encoding="utf-8")
    )
    assert source["pools"]["squat_main"]["exercises"] == list(reversed(current))


def test_template_write_waits_for_the_config_write_lock(tmp_path, monkeypatch):
    template = tmp_path / "session-types.v1.yaml"
    template.write_text("session_types: {}\n", encoding="utf-8")
    monkeypatch.setattr(paths, "session_types_yaml", lambda: template)
    monkeypatch.setattr(web_server, "TEMPLATE_BACKUPS", tmp_path / "backups")
    _assert_blocked_by_lock(lambda: web_server._write_template("session_types: {squat: {}}\n"))
    assert template.read_text(encoding="utf-8") == "session_types: {squat: {}}\n"
    backups = list((tmp_path / "backups").glob("session-types-*.yaml"))
    assert [b.read_text(encoding="utf-8") for b in backups] == ["session_types: {}\n"]


def test_generated_doc_refresh_waits_for_the_config_write_lock(monkeypatch):
    from tools import programme_summary as summary_tool
    from tools import workout_generation_example as example_tool

    calls: list[str] = []
    monkeypatch.setattr(build_catalogue, "write", lambda: calls.append("catalogue"))
    monkeypatch.setattr(summary_tool, "write", lambda: calls.append("summary"))
    monkeypatch.setattr(example_tool, "write", lambda: calls.append("example"))
    _assert_blocked_by_lock(web_server._refresh_generated_docs)
    assert calls == ["catalogue", "summary", "example"]


def test_build_catalogue_write_waits_for_the_config_write_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(build_catalogue, "ROOT", tmp_path)
    monkeypatch.setattr(build_catalogue, "generated", lambda: {"generated.txt": "fresh\n"})
    (tmp_path / "generated.txt").write_text("stale\n", encoding="utf-8")
    _assert_blocked_by_lock(build_catalogue.write)
    assert (tmp_path / "generated.txt").read_text(encoding="utf-8") == "fresh\n"


def test_build_catalogue_write_raises_when_it_never_converges(tmp_path, monkeypatch):
    monkeypatch.setattr(build_catalogue, "ROOT", tmp_path)
    (tmp_path / "generated.txt").write_text("0\n", encoding="utf-8")
    counter = iter(range(1, 100))
    # Every pass produces new content, so no pass ever finds the file current.
    monkeypatch.setattr(
        build_catalogue, "generated",
        lambda: {"generated.txt": f"{next(counter)}\n"},
    )
    with pytest.raises(RuntimeError, match="did not converge after 3 passes"):
        build_catalogue.write()
    # The file still holds one whole generated text, with no temporary left behind.
    assert (tmp_path / "generated.txt").read_text(encoding="utf-8").strip().isdigit()
    assert [p.name for p in tmp_path.iterdir()] == ["generated.txt"]


def test_atomic_write_text_replaces_and_preserves_mode(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("old\n", encoding="utf-8")
    os.chmod(path, 0o640)
    config_write.atomic_write_text(path, "new\n")
    assert path.read_text(encoding="utf-8") == "new\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert [p.name for p in tmp_path.iterdir()] == ["config.yaml"]


def test_atomic_write_text_failure_leaves_the_original(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    path.write_text("old\n", encoding="utf-8")

    def fail_replace(source: str, target: Path) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(config_write.os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        config_write.atomic_write_text(path, "new\n")
    assert path.read_text(encoding="utf-8") == "old\n"
    assert [p.name for p in tmp_path.iterdir()] == ["config.yaml"]


@pytest.mark.parametrize("concurrent", ["taxonomy", "catalogue"])
def test_add_rollback_preserves_a_concurrent_edit(tmp_path, monkeypatch, concurrent):
    """Rollback restores only files still holding exactly what the add wrote.

    The refresh stub simulates another process editing one source file mid-add and
    then failing the catalogue check: that file must survive rollback untouched,
    the other must be restored, and the generated outputs must be regenerated from
    the restored sources (the second refresh call).
    """
    _catalogue_root(tmp_path, monkeypatch)
    taxonomy_path = tmp_path / "config/exercises/taxonomy.v1.yaml"
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    taxonomy_before = taxonomy_path.read_text(encoding="utf-8")
    catalogue_before = catalogue_path.read_text(encoding="utf-8")
    edited = taxonomy_path if concurrent == "taxonomy" else catalogue_path
    refresh_calls: list[str] = []

    def refresh() -> list[str]:
        refresh_calls.append(catalogue_path.read_text(encoding="utf-8"))
        if len(refresh_calls) == 1:
            edited.write_text(
                edited.read_text(encoding="utf-8") + "# concurrent edit\n",
                encoding="utf-8",
            )
            return ["forced failure"]
        return []

    monkeypatch.setattr(exercise_add, "_refresh_outputs", refresh)
    with pytest.raises(ValueError, match="catalogue check failed") as excinfo:
        exercise_add.add(
            "added_row", PROPS, tax=TAX, pools={"accessory_row": None},
            regenerate=True,
        )

    # The concurrently edited file keeps both the add and the concurrent edit; the
    # other file is back to its pre-add snapshot.
    assert edited.read_text(encoding="utf-8").endswith("# concurrent edit\n")
    if concurrent == "taxonomy":
        assert "added_row" in taxonomy_path.read_text(encoding="utf-8")
        assert catalogue_path.read_text(encoding="utf-8") == catalogue_before
    else:
        assert taxonomy_path.read_text(encoding="utf-8") == taxonomy_before
        assert "added_row" in catalogue_path.read_text(encoding="utf-8")
    # Generated outputs were regenerated after the restore, and the preserved edit
    # is named on the error rather than silently kept.
    assert len(refresh_calls) == 2
    notes = getattr(excinfo.value, "__notes__", [])
    assert any("changed during the add" in note for note in notes)


def test_add_rollback_surfaces_a_failed_regeneration(tmp_path, monkeypatch):
    _catalogue_root(tmp_path, monkeypatch)
    taxonomy_path = tmp_path / "config/exercises/taxonomy.v1.yaml"
    catalogue_path = tmp_path / "config/catalogue.v1.yaml"
    taxonomy_before = taxonomy_path.read_text(encoding="utf-8")
    catalogue_before = catalogue_path.read_text(encoding="utf-8")
    calls = 0

    def refresh() -> list[str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return ["forced failure"]
        raise RuntimeError("regeneration exploded")

    monkeypatch.setattr(exercise_add, "_refresh_outputs", refresh)
    with pytest.raises(ValueError, match="catalogue check failed") as excinfo:
        exercise_add.add(
            "added_row", PROPS, tax=TAX, pools={"accessory_row": None},
            regenerate=True,
        )
    assert taxonomy_path.read_text(encoding="utf-8") == taxonomy_before
    assert catalogue_path.read_text(encoding="utf-8") == catalogue_before
    notes = getattr(excinfo.value, "__notes__", [])
    assert any("regeneration exploded" in note for note in notes)
    assert any("may be inconsistent" in note for note in notes)


@pytest.mark.parametrize("tool_name", ["programme_summary", "workout_generation_example"])
def test_generated_doc_tool_write_waits_for_the_lock(tmp_path, monkeypatch, tool_name):
    """Each generator the docs worker calls also locks and writes atomically itself,
    so a direct CLI/tool call cannot race an editor either."""
    from tools import programme_summary as summary_tool
    from tools import workout_generation_example as example_tool

    if tool_name == "programme_summary":
        tool, begin, end = summary_tool, summary_tool.summary.BEGIN, summary_tool.summary.END
        monkeypatch.setattr(tool.summary, "render", lambda: f"{begin}\nnew\n{end}")
    else:
        tool, begin, end = example_tool, example_tool.BEGIN, example_tool.END
        monkeypatch.setattr(tool, "render", lambda: f"{begin}\nnew\n{end}")
    doc = tmp_path / "doc.md"
    doc.write_text(f"before\n{begin}\nold\n{end}\nafter\n", encoding="utf-8")
    assert _assert_blocked_by_lock(lambda: tool.write(doc)) == 0
    assert doc.read_text(encoding="utf-8") == f"before\n{begin}\nnew\n{end}\nafter\n"
    assert [p.name for p in tmp_path.iterdir()] == ["doc.md"]

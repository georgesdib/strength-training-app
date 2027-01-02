"""How Python reaches the core for its configuration: failures, caching and saves (issue #172).

What the core answers is covered by `test_config_core_settings.py` and
`test_config_core_policies.py`.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from conftest import serving

from strength_coach import core_config, settings_profile
from strength_coach.prescribe import rust_prescriber
from strength_coach.store import db, repositories
from strength_coach.utils import paths
from strength_coach.web.server import create_server

ROOT = Path(__file__).resolve().parents[1]
RUST_CLI = ROOT / "rust" / "target" / "release" / "resolver-cli"
DAY = "2026-11-02"


@pytest.fixture
def conn(tmp_path) -> Iterator[sqlite3.Connection]:
    store = db.Store(str(tmp_path / "coach.db"))
    yield store.connection
    store.close()


@pytest.fixture
def link(tmp_path) -> Path:
    """A second path of the core that a test may break after saving it."""
    path = tmp_path / "resolver-cli"
    path.symlink_to(RUST_CLI)
    return path


@pytest.fixture
def calls(monkeypatch) -> list[str]:
    """The mode of every core call."""
    seen: list[str] = []
    real = rust_prescriber._run_rust_process

    def run(cli_path, timeout_seconds, document, *args, **kwargs):
        seen.append(" ".join(args))
        return real(cli_path, timeout_seconds, document, *args, **kwargs)

    monkeypatch.setattr(rust_prescriber, "_run_rust_process", run)
    core_config.clear_cache()
    return seen


def _save(conn, values, **extra):
    return settings_profile.save(conn, set_values=values, effective_from="2026-01-01", **extra)


def _script(path: Path, body: str) -> None:
    path.unlink()
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


def _missing(path: Path) -> None:
    path.unlink()


def _not_executable(path: Path) -> None:
    _script(path, "exit 0")
    path.chmod(0o644)


@pytest.mark.parametrize("damage, expected", [
    (_missing, "was not found"),
    (_not_executable, "is not allowed to run"),
    (lambda path: _script(path, "exec sleep 10"), "did not answer within 1 seconds"),
    (lambda path: _script(path, "cat >/dev/null; echo not json"), "failed"),
    (lambda path: _script(path, "cat >/dev/null; exit 3"), "failed"),
])
def test_a_core_that_cannot_run_says_what_is_wrong_and_what_to_do(
    conn, link, damage, expected,
) -> None:
    _save(conn, {"rust_resolver.cli_path": str(link), "rust_resolver.timeout_seconds": 1})
    damage(link)
    core_config.clear_cache()
    with pytest.raises(core_config.CoreConfigError) as raised:
        settings_profile.state(conn, DAY)
    assert raised.value.code == "core_unavailable"
    assert expected in str(raised.value)
    assert str(link) in str(raised.value)
    assert "cargo build" in str(raised.value)


def test_a_path_that_does_not_work_cannot_be_saved(conn, tmp_path) -> None:
    with pytest.raises(ValueError, match="cli_path.*was not found. Nothing was saved"):
        _save(conn, {"rust_resolver.cli_path": str(tmp_path / "nowhere")})
    assert settings_profile.history(conn) == []


@pytest.mark.parametrize("repair", [
    {"set_values": {"rust_resolver.cli_path": str(RUST_CLI)}},
    {"unset": ["rust_resolver.cli_path"]},
    {"reset": True},
])
def test_a_save_can_replace_a_path_that_stopped_working(conn, link, repair) -> None:
    _save(conn, {"rust_resolver.cli_path": str(link), "cardio.max_hr_bpm": 190})
    link.unlink()
    core_config.clear_cache()
    state = settings_profile.save(conn, effective_from="2026-01-01", **repair)
    assert state["resolved"]["cardio.max_hr_bpm"] == (200 if "reset" in repair else 190)


def test_one_answer_serves_every_reader_and_every_date_it_covers(conn, calls) -> None:
    _save(conn, {"cardio.max_hr_bpm": 190})
    core_config.clear_cache()
    calls.clear()
    settings_profile.state(conn, DAY)
    settings_profile.feature_settings(conn, "2026-06-01")
    settings_profile.resolved_registry({"cardio.max_hr_bpm": 190})
    assert core_config.definitions().by_key
    assert calls == ["--config-only"]
    settings_profile.feature_settings(conn, "2025-12-31")
    assert len(calls) == 2


def test_a_save_asks_the_core_once(conn, calls) -> None:
    settings_profile.state(conn, DAY)
    calls.clear()
    state = _save(conn, {"cardio.max_hr_bpm": 190})
    assert state["resolved"]["cardio.max_hr_bpm"] == 190
    settings_profile.feature_settings(conn, DAY)
    assert calls == ["--config-only"]


def test_an_edited_document_is_read_again(conn, calls, tmp_path, monkeypatch) -> None:
    folder = tmp_path / "config"
    shutil.copytree(
        paths.config_dir(), folder, ignore=shutil.ignore_patterns("*.local.yaml"),
    )
    monkeypatch.setattr(paths, "config_dir", lambda *parts: folder.joinpath(*parts))
    first = settings_profile.feature_settings(conn, DAY)
    (folder / "volume.local.yaml").write_text(
        yaml.safe_dump({"landmarks": {"squat": {"mev": 7}}}), encoding="utf-8",
    )
    second = settings_profile.feature_settings(conn, DAY)
    assert (first.volume.landmarks["squat"][0], second.volume.landmarks["squat"][0]) == (6, 7)
    assert len(calls) == 2
    (folder / "volume.local.yaml").write_text("landmarks: [", encoding="utf-8")
    with pytest.raises(core_config.CoreConfigError, match="volume.local.yaml is not valid YAML"):
        settings_profile.feature_settings(conn, DAY)


def _contradicting_row(conn) -> None:
    """A row an older version stored and could not read back."""
    repositories.append_settings_profile(
        conn, effective_from="2026-01-01",
        overrides={"e1rm.max_usable_reps": 5, "e1rm.max_reliable_reps": 8},
    )


def test_settings_that_contradict_each_other_stay_visible_and_can_be_corrected(conn) -> None:
    _contradicting_row(conn)
    state = settings_profile.state(conn, DAY)
    assert state["resolved"]["e1rm.max_usable_reps"] == 5
    assert state["budget"] == {}
    assert ["max_reliable_reps" in problem["key"] for problem in state["problems"]] == [True]
    with pytest.raises(core_config.CoreConfigError) as raised:
        settings_profile.feature_settings(conn, DAY)
    assert raised.value.code == "invalid_config"
    fixed = _save(conn, {"e1rm.max_reliable_reps": 4})
    assert fixed["problems"] == []
    assert fixed["budget"]


def _get(base: str, path: str) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(base + path, timeout=30) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, json.loads(exc.read())


def test_the_web_server_reports_a_missing_core_as_its_own_fault(conn, link, tmp_path) -> None:
    _save(conn, {"rust_resolver.cli_path": str(link)})
    conn.commit()
    link.unlink()
    core_config.clear_cache()
    server = create_server(tmp_path / "coach.db", host="127.0.0.1", port=0)
    with serving(server):
        base = f"http://127.0.0.1:{server.server_address[1]}"
        for path in ("/api/settings", "/api/settings/profile", "/api/settings/volume"):
            status, body = _get(base, path)
            assert (status, body["code"]) == (503, "core_unavailable"), path
            assert "cargo build" in body["error"]


def _check(tmp_path: Path) -> tuple[int, str]:
    done = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "check_config.py"), str(tmp_path / "coach.db")],
        capture_output=True, text=True, cwd=ROOT, env={"PYTHONPATH": str(ROOT)}, check=False,
    )
    return done.returncode, done.stdout


def test_the_check_command_names_keys_and_never_values(conn, tmp_path) -> None:
    conn.commit()
    code, text = _check(tmp_path)
    assert code == 0, text
    assert text.startswith("accepted:")
    repositories.append_settings_profile(
        conn, effective_from="2026-01-01",
        overrides={"resolver.top_set.mode": "private-word", "budget": {"tolerance": -77}},
    )
    conn.commit()
    code, text = _check(tmp_path)
    assert code == 1
    assert "settings_profile  resolver.top_set.mode" in text
    assert "private-word" not in text
    assert "77" not in text

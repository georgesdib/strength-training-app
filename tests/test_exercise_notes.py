"""Setup notes: storage, cache invalidation, and the web editor's save path."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request

import pytest
from conftest import make_training

from strength_coach.store import db, exercise_notes, importer
from strength_coach.utils import exercises, paths
from strength_coach.web import exercise_reference, reference_bundle
from strength_coach.web import server as web_server
from strength_coach.web.server import create_server


@pytest.fixture(autouse=True)
def _isolate_taxonomy_cache():
    exercises.reload_taxonomy()
    yield
    exercises.reload_taxonomy()


def _temp_overrides(tmp_path, monkeypatch):
    target = tmp_path / "overrides.v1.yaml"
    target.write_text("schema_version: '1.0.0'\nentities: {}\n")
    monkeypatch.setattr(paths, "exercise_overrides_yaml", lambda: target)
    exercises.reload_taxonomy()
    return target


def test_note_is_stored_normalized_and_cleared(tmp_path):
    path = tmp_path / "coach.db"
    store = db.Store(path)
    try:
        conn = store.connection
        assert exercise_notes.get(conn, "competition_squat") == ""
        result = exercise_notes.set_note(
            conn, "competition_squat", "  pin 7\nseat 3  ", device_id="device-1"
        )
        assert result["note"] == "pin 7\nseat 3"
        assert result["updated_at"]
        row = conn.execute(
            "SELECT note, updated_by_device_id FROM exercise_note WHERE exercise_id = ?",
            ("competition_squat",),
        ).fetchone()
        assert tuple(row) == ("pin 7\nseat 3", "device-1")
        assert exercise_reference.detail(conn, "competition_squat")["note"] == "pin 7\nseat 3"

        cleared = exercise_notes.set_note(conn, "competition_squat", "  ")
        assert cleared["note"] == ""
        assert cleared["updated_at"] is None
        assert exercise_notes.get(conn, "competition_squat") == ""
        assert exercise_reference.detail(conn, "competition_squat")["note"] == ""
    finally:
        store.close()


def test_note_rejects_bad_values_and_unknown_exercises(tmp_path):
    path = tmp_path / "coach.db"
    store = db.Store(path)
    try:
        conn = store.connection
        with pytest.raises(ValueError, match="must be a string"):
            exercise_notes.set_note(conn, "competition_squat", 4)
        with pytest.raises(ValueError, match="at most 2000"):
            exercise_notes.set_note(conn, "competition_squat", "x" * 2001)
        with pytest.raises(LookupError, match="unknown exercise"):
            exercise_notes.set_note(conn, "not_an_exercise", "x")
        assert conn.execute("SELECT COUNT(*) FROM exercise_note").fetchone()[0] == 0
    finally:
        store.close()


def test_note_edit_invalidates_only_that_bundle_entry(tmp_path):
    path = tmp_path / "coach.db"
    store = db.Store(path)
    try:
        conn = store.connection
        before_signal = web_server._reference_bundle_signal(path)
        before = reference_bundle._entry_fingerprint(
            conn, "competition_squat", before_signal
        )
        other_before = reference_bundle._entry_fingerprint(
            conn, "competition_bench_press", before_signal
        )
        exercise_notes.set_note(conn, "competition_squat", "pin 7")
        after_signal = web_server._reference_bundle_signal(path)
        after = reference_bundle._entry_fingerprint(
            conn, "competition_squat", after_signal
        )
        other_after = reference_bundle._entry_fingerprint(
            conn, "competition_bench_press", after_signal
        )
        assert after_signal[5] != before_signal[5]
        assert after != before
        assert other_after == other_before
    finally:
        store.close()


def test_note_edit_rebuilds_only_that_exercise_entry(tmp_path):
    path = tmp_path / "coach.db"
    db.Store(path).close()

    def builder(conn, exercise_id, *, entities=None, session_ids=None):
        return {"exercise_id": exercise_id, "note": exercise_notes.get(conn, exercise_id)}

    service = reference_bundle.ReferenceBundleService(
        path,
        signal=lambda: web_server._reference_bundle_signal(path),
        entry_builder=builder,
    )
    assert service.wait_until_ready()

    def wait_for_build():
        deadline = time.time() + 30
        while time.time() < deadline:
            thread = service._thread
            if thread is None or not thread.is_alive():
                return
            time.sleep(0.01)
        raise AssertionError("the reference bundle build did not finish")

    wait_for_build()
    total = len(exercises.taxonomy().entities)
    assert service.last_rebuilt == total
    assert service.stale() is False

    store = db.Store(path)
    try:
        exercise_notes.set_note(store.connection, "competition_squat", "pin 7")
    finally:
        store.close()
    assert service.stale() is True
    wait_for_build()
    service.snapshot()
    assert service.last_rebuilt == 1
    assert service._entries["competition_squat"]["note"] == "pin 7"
    assert service.stale() is False


def _web_request(base, path, *, payload=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        base + path,
        data=data,
        headers={"Content-Type": "application/json"} if data is not None else {},
        method="POST" if data is not None else "GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        finally:
            exc.close()


def test_web_exercise_editor_saves_the_note(tmp_path, monkeypatch):
    _temp_overrides(tmp_path, monkeypatch)
    path = tmp_path / "coach.db"
    store = db.Store(path)
    training = make_training([{
        "Date": "2024-01-01", "Exercise": "Competition Squat",
        "Weight_Used": "100", "RIR": "2", "Reps_Done": "3",
    }])
    importer.import_export(
        store.connection, training,
        training_sha256=importer.sha256_frame(training),
    )
    store.close()
    httpd = create_server(path, "127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        status, catalog = _web_request(base, "/api/exercises/catalog")
        assert status == 200
        assert next(r for r in catalog["entities"] if r["id"] == "competition_squat")["note"] == ""

        status, saved = _web_request(base, "/api/exercises", payload={
            "id": "competition_squat", "props": {}, "note": "  pin 7  ",
        })
        assert status == 200, saved
        assert next(r for r in saved["entities"] if r["id"] == "competition_squat")["note"] == "pin 7"

        status, detail = _web_request(base, "/api/exercises/catalog")
        assert status == 200
        assert next(r for r in detail["entities"] if r["id"] == "competition_squat")["note"] == "pin 7"

        status, saved = _web_request(base, "/api/exercises", payload={
            "id": "competition_squat", "props": {}, "note": "x" * 2001,
        })
        assert status == 400
        assert "note" in saved["fields"]

        status, cleared = _web_request(base, "/api/exercises", payload={
            "id": "competition_squat", "props": {}, "note": "",
        })
        assert status == 200
        assert next(r for r in cleared["entities"] if r["id"] == "competition_squat")["note"] == ""
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)

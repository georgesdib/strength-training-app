"""Session review: health facts, the review model call and the web route."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest
from intelligence_support import enabled_config, service

from strength_coach import workout
from strength_coach.agents.client import LLMResponse
from strength_coach.intelligence import INTERNAL_PRINCIPAL
from strength_coach.intelligence import config as intelligence_config
from strength_coach.intelligence.model import review as review_model
from strength_coach.intelligence.registry import CAPABILITIES
from strength_coach.store import db, repositories
from strength_coach.web import server

PLAN = {
    "for_date": "2026-11-02",
    "session_type": "hinge",
    "items": [
        {
            "exercise_id": "trap_bar_deadlift",
            "sets": 2,
            "reps_low": 3,
            "reps_high": 5,
            "load_kg": 100,
            "rir_target": 2,
            "e1rm_kg": 120.0,
            "e1rm_ref": "set:s0/1",
            "e1rm_quality": "ok",
            "e1rm_age_days": 2,
        },
    ],
}
READINESS = {
    "sleep": 4, "energy": 4, "mood": 4, "soreness": 2, "stress": 3,
    "nutrition": 4, "hydration": 4,
}


@pytest.fixture()
def conn():
    store = db.Store(":memory:")
    try:
        yield store.connection
    finally:
        store.close()


class ChatClient:
    model = "fake-model"
    prompts: list[str] = []

    @property
    def available(self):
        return True

    def complete(self, prompt, *, system=None, max_tokens=None):
        type(self).prompts.append(prompt)
        return LLMResponse(
            text=json.dumps(
                {
                    "answer": (
                        "The second set carried the same load, so the flag is about the RIR drift "
                        "rather than a load change."
                    ),
                    "suggestions": [],
                    "estimates": [],
                }
            ),
            model=self.model,
            tokens=11,
        )


def _completed_workout(conn) -> str:
    started = workout.start(
        conn, for_date=PLAN["for_date"], plan=PLAN, readiness=READINESS
    )
    workout_id = started["workout_id"]
    workout.add_set(
        conn, workout_id, exercise_id="trap_bar_deadlift",
        load_kg=100, reps=5, rir=2,
    )
    workout.end(
        conn, workout_id, session_rpe=7, duration_min=50,
        productivity=4, notes="private note text",
    )
    conn.execute(
        "INSERT INTO session_form_rating (session_id, exercise_id, rating, note) "
        "VALUES (?, ?, ?, ?)",
        (workout_id, "trap_bar_deadlift", 4, "felt clean"),
    )
    repositories.append_symptom(
        conn,
        logged_on="2026-11-02",
        timing="post_session",
        region="core",
        level=1,
        settled_within_48h=True,
        note="mild tightness",
        attributed_session_id=workout_id,
        attributed_exercise_id="trap_bar_deadlift",
        onset_on="2026-11-02",
        attribution_confidence="strong",
        side="central",
    )
    return workout_id


def _review_facts(conn, **arguments):
    return service(conn).execute(
        INTERNAL_PRINCIPAL, "get_session_review_facts", arguments
    )


def test_review_facts_include_notes_forms_and_symptoms(conn):
    workout_id = _completed_workout(conn)
    result = _review_facts(conn, workout_id=workout_id)
    assert result.ok, result.error
    env = result.envelope
    assert env.privacy.classification == "health"
    assert env.facts["notes"].value["session"] == "private note text"
    assert env.facts["form_ratings"].value == [
        {"exercise_id": "trap_bar_deadlift", "rating": 4, "note": "felt clean"}
    ]
    symptoms = env.facts["symptoms"].value
    assert len(symptoms) == 1
    assert symptoms[0]["region"] == "core"
    assert symptoms[0]["level"] == 1
    assert env.capability == "get_session_review_facts"


def test_review_facts_capability_is_registered_but_not_narratable(conn):
    spec = CAPABILITIES.get("get_session_review_facts")
    assert spec.narratable is False
    assert CAPABILITIES.get("get_session_details").narratable is False


def test_review_facts_has_no_mcp_tool():
    # The tool-argument table lives in the optional MCP transport package, so the base install
    # (requirements.lock without the "intelligence" extra) cannot import it. The claim under
    # test is about that table only.
    pytest.importorskip("mcp")
    from strength_coach.intelligence.mcp import validation

    assert "get_session_review_facts" not in validation.ARGUMENTS


class ReviewClient:
    model = "fake-model"
    calls: list[tuple[str, int | None]] = []

    @property
    def available(self):
        return True

    def complete(self, prompt, *, system=None, max_tokens=None):
        type(self).calls.append((system, max_tokens))
        return LLMResponse(
            text=json.dumps(
                {
                    "headline": "Hinge session matched the plan",
                    "assessment": (
                        "You hit both planned 100 kg sets at 5 reps with 2 in reserve. "
                        "The session is on plan; the mild core reading is the only flag."
                    ),
                    "findings": [
                        "Both prescribed sets were completed at the planned load and reps."
                    ],
                    "strengths": ["Load and reps matched the frozen prescription."],
                    "concerns": ["A level 1 core reading was recorded after the session."],
                    "questions": ["Was the tightness during the hinge or afterwards?"],
                    "estimates": [],
                }
            ),
            model=self.model,
            tokens=42,
        )


def test_run_review_requests_the_full_output_budget(conn):
    workout_id = _completed_workout(conn)
    envelope = _review_facts(conn, workout_id=workout_id).envelope
    ReviewClient.calls = []
    result = review_model.run_review(ReviewClient(), envelope)
    assert result["headline"].startswith("Hinge session")
    assert result["assessment"].startswith("You hit both planned")
    assert result["tokens"] == 42
    assert ReviewClient.calls[0][1] == review_model.REVIEW_MAX_TOKENS


def test_review_parse_rejects_unknown_field_and_warns_on_invented_number(conn):
    workout_id = _completed_workout(conn)
    envelope = _review_facts(conn, workout_id=workout_id).envelope
    with pytest.raises(review_model.ReviewValidationError):
        review_model.parse(
            json.dumps({"headline": "x", "assessment": "y", "findings": ["z"], "extra": 1}),
            envelope,
            model="fake",
        )
    review = review_model.parse(
        json.dumps(
            {
                "headline": "A 999 kg session",
                "assessment": "The load was far above the facts.",
                "findings": ["The bar moved."],
            }
        ),
        envelope,
        model="fake",
    )
    assert any("999" in warning for warning in review["warnings"])


def test_prompt_refuses_oversized_facts(conn, monkeypatch):
    workout_id = _completed_workout(conn)
    envelope = _review_facts(conn, workout_id=workout_id).envelope
    monkeypatch.setattr(review_model, "MAX_REVIEW_FACTS_CHARS", 10)
    with pytest.raises(review_model.ReviewValidationError):
        review_model._prompt(envelope)


@pytest.fixture()
def web(tmp_path: Path, monkeypatch):
    path = tmp_path / "coach.db"
    store = db.Store(path)
    try:
        _completed_workout(store.connection)
        store.connection.commit()
        session_id = store.connection.execute(
            "SELECT session_id FROM session ORDER BY created_at DESC LIMIT 1"
        ).fetchone()["session_id"]
    finally:
        store.close()
    ReviewClient.calls = []
    monkeypatch.setattr(
        server, "load_settings",
        lambda: SimpleNamespace(
            enabled=True, daily_tokens=150_000, provider="deepseek", model="fake-model"
        ),
    )
    monkeypatch.setattr(server, "build_client", lambda settings=None: ReviewClient())
    monkeypatch.setattr(
        intelligence_config, "load_config", lambda path=None: enabled_config()
    )
    httpd = server.create_server(path, "127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}", path, session_id
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _post(base, path, body):
    request = urllib.request.Request(
        base + path,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode() or "{}")


def test_review_route_requires_consent(web):
    base, _, session_id = web
    status, body = _post(base, "/api/intelligence/review", {"session_id": session_id})
    assert status == 400
    assert "consent" in json.dumps(body)
    assert ReviewClient.calls == []


def test_review_route_returns_review_and_writes_run_event(web):
    base, path, session_id = web
    status, body = _post(
        base,
        "/api/intelligence/review",
        {"session_id": session_id, "health_consent": True},
    )
    assert status == 200, body
    assert body["review"]["headline"].startswith("Hinge session")
    assert body["run_id"]
    assert body["tokens"] == 42
    store = db.Store(path)
    try:
        kinds = [
            row["kind"]
            for row in store.connection.execute(
                "SELECT kind FROM run_event ORDER BY seq"
            ).fetchall()
        ]
        assert kinds == ["input", "llm_output", "artifact"]
        review_event = store.connection.execute(
            "SELECT payload FROM run_event WHERE kind = 'artifact'"
        ).fetchone()
        payload = json.loads(review_event["payload"])
        assert payload["type"] == "session_review"
        assert payload["session_id"] == session_id
        assert "Hinge session" in payload["headline"]
    finally:
        store.close()


def test_narrate_route_refuses_the_session_capability(web):
    base, _, session_id = web
    status, body = _post(
        base,
        "/api/intelligence/narrate",
        {"capability": "get_session_details", "payload": {"session_id": session_id}},
    )
    assert status == 400
    assert "narrate path" in json.dumps(body)


def test_review_chat_requires_consent(web):
    base, _, session_id = web
    status, body = _post(
        base,
        "/api/intelligence/review/chat",
        {
            "session_id": session_id,
            "review_run_id": "missing",
            "messages": [{"role": "user", "content": "Why?"}],
        },
    )
    assert status == 400
    assert "consent" in json.dumps(body)
    assert ReviewClient.calls == []


def test_review_chat_rejects_an_unknown_run(web):
    base, _, session_id = web
    status, body = _post(
        base,
        "/api/intelligence/review/chat",
        {
            "session_id": session_id,
            "review_run_id": "missing",
            "messages": [{"role": "user", "content": "Why?"}],
            "health_consent": True,
        },
    )
    assert status == 400
    assert "no stored review" in json.dumps(body)


def test_review_chat_answers_from_the_stored_review(web, monkeypatch):
    base, _, session_id = web
    status, review = _post(
        base,
        "/api/intelligence/review",
        {"session_id": session_id, "health_consent": True},
    )
    assert status == 200, review
    ChatClient.prompts = []
    monkeypatch.setattr(server, "build_client", lambda settings=None: ChatClient())
    status, body = _post(
        base,
        "/api/intelligence/review/chat",
        {
            "session_id": session_id,
            "review_run_id": review["run_id"],
            "messages": [{"role": "user", "content": "Why was the second set flagged?"}],
            "health_consent": True,
        },
    )
    assert status == 200, body
    assert body["answer"].startswith("The second set")
    assert "get_session_review_facts" in body["tools"]
    assert "prior_review" in body["tools"]
    assert ChatClient.prompts and "prior_review" in ChatClient.prompts[-1]

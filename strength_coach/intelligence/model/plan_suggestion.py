"""Model-authored workout plan amendment suggestions (proposal only)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from strength_coach.agents.client import LLMClient, LLMUnavailable

MAX_OPERATIONS = 8
MAX_REPLY_CHARS = 2000

OPERATION_KEYS: dict[str, set[str]] = {
    "edit": {
        "op", "plan_item_index", "sets", "reps_low", "reps_high",
        "rir_target", "set_groups",
    },
    "substitute": {"op", "plan_item_index", "exercise_id"},
    "add": {
        "op", "after_plan_item_index", "exercise_id", "sets",
        "reps_low", "reps_high", "rir_target",
    },
}
GROUP_KEYS = {"group_index", "sets", "reps_low", "reps_high", "rir_target"}

SYSTEM_PROMPT = (
    "You are a training-plan amendment assistant. Propose changes to the supplied current "
    "iOS issued plan using only the listed operations. Return strict JSON only with keys "
    "reply (string) and operations (array). Allowed operations: edit "
    "({op:'edit', plan_item_index, sets?, reps_low?, reps_high?, rir_target?, set_groups?}), "
    "substitute ({op:'substitute', plan_item_index, exercise_id}) and add "
    "({op:'add', after_plan_item_index, exercise_id, sets, reps_low, reps_high, rir_target?}). "
    "For a structured item edit, set_groups entries carry group_index, sets, reps_low, "
    "reps_high and rir_target. Use only exercise ids from allowed_exercises. Never include "
    "load_kg, weights, deletions, or changes to plan id, date, or session type: the server "
    "resolves all loads (the Rust core when its flag is on, otherwise Python) and validates "
    "the result. Constraints and suitability are authoritative; do not "
    "propose a vetoed exercise. Return an empty operations array when no change is needed, and "
    "explain the proposal briefly in reply."
)


class PlanSuggestionError(ValueError):
    """The model reply did not match the proposal schema."""


def _json_object(text: str) -> dict[str, Any]:
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise PlanSuggestionError("the answer was not JSON")
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError as exc:
        raise PlanSuggestionError(f"the answer was not JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise PlanSuggestionError("the answer must be a JSON object")
    return data


def parse(text: str) -> dict[str, Any]:
    """Parse and strictly validate one model proposal before server-side validation."""
    data = _json_object(text)
    unknown = set(data) - {"reply", "operations"}
    if unknown:
        raise PlanSuggestionError(f"unknown fields: {', '.join(sorted(unknown))}")
    reply = data.get("reply")
    if not isinstance(reply, str) or not reply.strip():
        raise PlanSuggestionError("reply must be a non-empty string")
    raw_operations = data.get("operations", [])
    if not isinstance(raw_operations, list) or len(raw_operations) > MAX_OPERATIONS:
        raise PlanSuggestionError(
            f"operations must be a list of at most {MAX_OPERATIONS} objects"
        )
    operations: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_operations):
        if not isinstance(raw, Mapping):
            raise PlanSuggestionError(f"operations[{index}] must be an object")
        op = raw.get("op")
        if not isinstance(op, str) or op not in OPERATION_KEYS:
            raise PlanSuggestionError(f"operations[{index}].op is not supported")
        allowed = OPERATION_KEYS[op]
        extra = sorted(set(raw) - allowed)
        if extra:
            raise PlanSuggestionError(
                f"operations[{index}] has unsupported field(s): " + ", ".join(extra)
            )
        if "set_groups" in raw:
            groups = raw.get("set_groups")
            if not isinstance(groups, list) or not groups:
                raise PlanSuggestionError(
                    f"operations[{index}].set_groups must be a non-empty list"
                )
            for group_index, group in enumerate(groups):
                if not isinstance(group, Mapping):
                    raise PlanSuggestionError(
                        f"operations[{index}].set_groups[{group_index}] must be an object"
                    )
                extra_group = sorted(set(group) - GROUP_KEYS)
                if extra_group:
                    raise PlanSuggestionError(
                        f"operations[{index}].set_groups[{group_index}] has unsupported "
                        "field(s): " + ", ".join(extra_group),
                    )
        operations.append(dict(raw))
    return {"reply": reply.strip()[:MAX_REPLY_CHARS], "operations": operations}


def run_plan_suggestion(
    client: LLMClient,
    *,
    facts: Mapping[str, Any],
    messages: list[dict[str, str]],
) -> dict[str, Any]:
    """Ask the configured model for one schema-checked plan proposal."""
    if not client.available:
        raise LLMUnavailable("no model is configured (NullLLM)")
    history = "\n".join(
        f"{message['role']}: {message['content']}" for message in messages[-10:]
    )
    prompt = (
        "Current plan facts (JSON):\n"
        + json.dumps(facts, separators=(",", ":"), default=str)
        + "\n\nConversation:\n"
        + history
    )
    response = client.complete(prompt, system=SYSTEM_PROMPT, max_tokens=1200)
    parsed = parse(response.text)
    return {
        "reply": parsed["reply"],
        "operations": parsed["operations"],
        "tokens": response.tokens,
        "model": response.model or client.model,
    }

"""Runs the graph for one chat turn and turns its output into a flat event stream.

Used by the API (SSE) and by tests/CLI. Each turn gets its own LangGraph
thread id (`turn_id`), so a turn paused for human approval can be resumed
later with `resume_turn`. Conversation continuity across turns comes from
the memory layer, keyed by `session_id`.
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

from langgraph.types import Command

from app.agents.graph import get_graph
from app.auth.rbac import User
from app.config import get_settings
from app.logging_setup import get_logger

log = get_logger(__name__)

# turn_id -> owner user_id, so only the user who started a turn can approve/resume it.
_PENDING: dict[str, str] = {}


def _config(turn_id: str, user: User, session_id: str) -> dict:
    return {
        "configurable": {"thread_id": turn_id},
        "run_id": uuid.UUID(turn_id),  # makes the LangSmith root run id == turn id (used for feedback)
        "run_name": "chat_turn",
        "tags": [f"role:{user.role.value}"],
        "metadata": {"user_id": user.user_id, "role": user.role.value, "session_id": session_id, "turn_id": turn_id},
        "recursion_limit": 40,
    }


async def _stream(graph_input: Any, config: dict, turn_id: str, user: User) -> AsyncIterator[dict]:
    graph = get_graph()
    async for mode, payload in graph.astream(graph_input, config, stream_mode=["custom", "updates"]):
        if mode == "custom":
            yield payload
        elif mode == "updates" and "__interrupt__" in payload:
            interrupt = payload["__interrupt__"][0]
            _PENDING[turn_id] = user.user_id
            yield {"type": "approval_required", "turn_id": turn_id, **interrupt.value}
            return

    state = (await graph.aget_state(config)).values
    _PENDING.pop(turn_id, None)
    yield {
        "type": "final",
        "turn_id": turn_id,
        "answer": state.get("answer", ""),
        "citations": state.get("citations", []),
        "validation": state.get("validation", {}),
        "intent": state.get("intent"),
        "plan": state.get("plan", []),
        "degraded": sorted(set(state.get("degraded") or [])),
        "errors": state.get("errors", []),
        "research_stats": (state.get("research") or {}).get("stats"),
        "langsmith": get_settings().langsmith_tracing,
    }


async def run_turn(question: str, user: User, session_id: str) -> AsyncIterator[dict]:
    turn_id = str(uuid.uuid4())
    yield {"type": "turn_started", "turn_id": turn_id, "session_id": session_id}
    initial = {"question": question, "user_id": user.user_id, "session_id": session_id, "turn_id": turn_id}
    async for event in _stream(initial, _config(turn_id, user, session_id), turn_id, user):
        yield event


async def resume_turn(turn_id: str, approved: bool, user: User, session_id: str) -> AsyncIterator[dict]:
    from app.errors import AuthorizationError, InvalidRequestError

    owner = _PENDING.get(turn_id)
    if owner is None:
        raise InvalidRequestError("No turn awaiting approval with that id.")
    if owner != user.user_id:
        raise AuthorizationError("Only the user who started this turn can approve it.")
    config = _config(turn_id, user, session_id)
    config["run_id"] = uuid.uuid4()  # a resume is a new LangSmith run linked by thread metadata
    yield {"type": "turn_resumed", "turn_id": turn_id, "approved": approved}
    async for event in _stream(Command(resume={"approved": approved, "approver": user.user_id}), config, turn_id, user):
        yield event

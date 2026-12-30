"""Helpers shared by agent nodes."""
from __future__ import annotations

import functools
import time
from collections.abc import Awaitable, Callable

from langgraph.errors import GraphBubbleUp

from app.agents.state import AgentState
from app.auth.rbac import User, get_user
from app.logging_setup import get_logger
from app.observability import emit
from app.retrieval.documents import Chunk
from app.tools.registry import ToolContext

log = get_logger("agents")

NodeFn = Callable[[AgentState], Awaitable[dict]]


def agent_node(name: str, *, on_error: Callable[[AgentState, Exception], dict] | None = None):
    """Wrap a node so that it reports start/finish to the activity stream and never
    lets an unexpected exception escape into the graph. A crashing agent becomes an
    entry in `errors` and the graph continues with whatever the other agents produced.
    """

    def decorator(fn: NodeFn) -> NodeFn:
        @functools.wraps(fn)
        async def wrapper(state: AgentState) -> dict:
            started = time.perf_counter()
            emit("node", node=name, status="started")
            try:
                update = await fn(state)
            except GraphBubbleUp:
                # interrupt() for human-in-the-loop must propagate to LangGraph.
                raise
            except Exception as exc:
                log.exception("agent_failed", agent=name)
                emit("node", node=name, status="failed", error=f"{type(exc).__name__}: {exc}")
                update = on_error(state, exc) if on_error else {}
                update.setdefault("errors", [])
                update["errors"] = update["errors"] + [{"agent": name, "error": f"{type(exc).__name__}: {exc}", "recoverable": True}]
                return update
            emit("node", node=name, status="completed", duration_ms=int((time.perf_counter() - started) * 1000))
            return update

        return wrapper

    return decorator


def advance_on_error(state: AgentState, exc: Exception) -> dict:
    """Error policy for task agents: skip the failed task, keep going."""
    return {"task_index": state.get("task_index", 0) + 1, "degraded": [f"task_failed:{type(exc).__name__}"]}


def current_user(state: AgentState) -> User:
    return get_user(state["user_id"])


def tool_context(state: AgentState, *, approved: bool = False, shared: dict | None = None) -> ToolContext:
    return ToolContext(user=current_user(state), session_id=state.get("session_id", ""), approved=approved, shared=shared or {})


def current_task(state: AgentState) -> dict | None:
    plan = state.get("plan") or []
    index = state.get("task_index", 0)
    return plan[index] if index < len(plan) else None


def chunk_to_evidence(chunk: Chunk, score: float = 0.0) -> dict:
    m = chunk.metadata
    return {
        "chunk_id": chunk.chunk_id, "doc_id": chunk.doc_id, "title": m.get("title"), "section": m.get("section"),
        "department": m.get("department"), "document_type": m.get("document_type"),
        "access_level": m.get("access_level"), "created_date": m.get("created_date"), "text": chunk.text,
        "score": score, "rerank_score": score, "dense_score": None, "sparse_score": None,
        "namespace": m.get("department"), "sanitized": False,
    }

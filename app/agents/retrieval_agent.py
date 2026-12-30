"""Retrieval agent: focused RAG via the `knowledge_search` tool.

Goes through the tool registry (not the knowledge base directly) so the same
RBAC, validation and audit path applies as for any other tool.

* Follow-ups: when the supervisor pins documents cited in earlier turns, a
  pinned search and an open search run concurrently and are merged, so a
  wrong pin cannot trap the conversation on irrelevant documents.
* Corrective retrieval: if the filtered open search returns nothing useful,
  it is retried once without the supervisor's filters - a mis-guessed filter
  (e.g. the wrong document type) should not produce an empty answer.
"""
from __future__ import annotations

import asyncio

from app.agents.common import advance_on_error, agent_node, current_task, tool_context
from app.agents.state import AgentState
from app.config import get_settings
from app.observability import emit
from app.tools.registry import ToolResult, execute_tool

MIN_USEFUL_SCORE = 0.2


def _search_args(state: AgentState, task: dict | None, *, with_filters: bool, pinned: bool = False) -> dict:
    args: dict = {"query": state.get("standalone_question") or state["question"], "top_k": get_settings().retrieval_top_k}
    if with_filters:
        flt = state.get("filters") or {}
        for key in ("document_type", "department", "since", "until"):
            if flt.get(key):
                args[key] = flt[key]
    task_args = (task or {}).get("args") or {}
    for key in ("department", "document_type"):
        if task_args.get(key):
            args[key] = task_args[key]
    if pinned:
        args = {"query": args["query"], "top_k": args["top_k"], "doc_ids": task_args["doc_ids"]}
    return args


def _best(evidence: list[dict]) -> float:
    return max((e.get("rerank_score") or e.get("score") or 0.0 for e in evidence), default=0.0)


async def _open_search(state: AgentState, task: dict | None, ctx) -> ToolResult:
    args = _search_args(state, task, with_filters=True)
    result = await execute_tool("knowledge_search", args, ctx)
    if result.status == "ok" and _best(result.output["evidence"]) < MIN_USEFUL_SCORE and len(args) > 2:
        emit("retrieval", status="corrective_retry", reason="weak results with filters; retrying without filters")
        result = await execute_tool("knowledge_search", _search_args(state, None, with_filters=False), ctx)
    return result


@agent_node("retrieval_agent", on_error=advance_on_error)
async def retrieval_agent(state: AgentState) -> dict:
    task = current_task(state)
    ctx = tool_context(state)
    update: dict = {"task_index": state.get("task_index", 0) + 1, "evidence": [], "degraded": [], "errors": []}

    searches = [_open_search(state, task, ctx)]
    if ((task or {}).get("args") or {}).get("doc_ids"):
        emit("retrieval", status="follow_up", pinned_documents=task["args"]["doc_ids"])
        searches.append(execute_tool("knowledge_search", _search_args(state, task, with_filters=False, pinned=True), ctx))

    for result in await asyncio.gather(*searches):
        if result.status != "ok":
            update["errors"].append({"agent": "retrieval_agent", "error": result.error, "recoverable": True})
            continue
        update["evidence"].extend(result.output["evidence"])
        if result.output.get("degraded"):
            update["degraded"].append("vector_db")
    return update

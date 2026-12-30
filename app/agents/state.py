"""Shared LangGraph state.

State management principles for multi-agent collaboration:

* **Each agent owns its own keys.** Retrieval writes `evidence`, research
  writes `research`, the tool agent writes `tool_results`, the response agent
  writes `draft`. No agent overwrites another agent's output, so one agent
  misbehaving cannot silently corrupt the others' work.
* **Append-only channels with reducers** for things several agents
  contribute to (`evidence`, `tool_results`, `errors`, `degraded`). Evidence
  is de-duplicated by `chunk_id` in its reducer.
* **Errors are data, not exceptions.** A failing agent records
  `{"agent", "error", "recoverable"}` in `errors` and returns; downstream
  agents read it and degrade (e.g. the response agent says the directory is
  unavailable instead of inventing an answer). This contains the "butterfly
  effect" of one failure rippling through the graph.
* **Identity is never taken from the model.** `user_id` comes from the
  verified token; agents re-load the `User` from it for every authorisation.
"""
from __future__ import annotations

import operator
from typing import Annotated, Any, TypedDict


def merge_evidence(existing: list[dict] | None, new: list[dict] | None) -> list[dict]:
    seen = {e["chunk_id"]: e for e in (existing or [])}
    for item in new or []:
        current = seen.get(item["chunk_id"])
        if current is None or (item.get("rerank_score") or 0) > (current.get("rerank_score") or 0):
            seen[item["chunk_id"]] = item
    return list(seen.values())


class Task(TypedDict, total=False):
    agent: str            # retrieval | research | tools
    tool: str
    args: dict
    reason: str


class AgentState(TypedDict, total=False):
    # --- request (set by the API) ---
    question: str
    user_id: str
    session_id: str
    turn_id: str

    # --- guard ---
    guard: dict

    # --- memory (read at start) ---
    memory_context: str
    user_facts: list[str]
    recalled: list[dict]
    recent_sources: list[str]

    # --- supervisor ---
    intent: str
    standalone_question: str
    filters: dict
    plan: list[Task]
    task_index: int
    approvals: dict[str, bool]

    # --- agent outputs ---
    evidence: Annotated[list[dict], merge_evidence]
    tool_results: Annotated[list[dict], operator.add]
    research: dict[str, Any]

    # --- response & validation ---
    draft: str
    answer: str
    citations: list[dict]
    validation: dict
    attempts: int
    validator_feedback: str

    # --- cross-cutting ---
    errors: Annotated[list[dict], operator.add]
    degraded: Annotated[list[str], operator.add]
    status: str

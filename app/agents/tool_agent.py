"""Tool agent and human-in-the-loop approval node.

The tool agent executes exactly one planned tool call per visit, always via
`execute_tool` (RBAC + schema validation + timeout + audit).

`python_analysis` is special: the supervisor only names the dataset; the code
is generated here from the actual record schema, validated by the sandbox,
and replaced by a deterministic template if generation or execution fails.

State-changing tools (`requires_approval=True`) are preceded by the
`approval` node, which pauses the graph with `interrupt()` until a human
approves or rejects through the API. The checkpointer keeps the paused state.
"""
from __future__ import annotations

import json
import re

from langgraph.types import interrupt

from app.agents.common import advance_on_error, agent_node, current_task, current_user, tool_context
from app.agents.prompts import ANALYSIS_CODE_SYSTEM
from app.agents.state import AgentState
from app.errors import LLMError
from app.llm.client import get_llm
from app.observability import emit
from app.retrieval.knowledge_base import get_knowledge_base
from app.tools.registry import ToolResult, execute_tool, get_tool


def needs_approval(state: AgentState) -> bool:
    task = current_task(state)
    if not task or task.get("agent") != "tools":
        return False
    spec = get_tool(task.get("tool") or "")
    if spec is None or not spec.requires_approval:
        return False
    # Don't bother a human for a call the user isn't allowed to make anyway; the registry will deny it.
    if not current_user(state).can(spec.permission):
        return False
    return str(state.get("task_index", 0)) not in (state.get("approvals") or {})


@agent_node("human_approval")
async def approval_node(state: AgentState) -> dict:
    task = current_task(state)
    index = str(state.get("task_index", 0))
    decision = interrupt({
        "type": "approval_required",
        "tool": task["tool"],
        "args": task.get("args") or {},
        "reason": task.get("reason") or "State-changing operation",
        "message": f"The assistant wants to run '{task['tool']}'. Approve?",
    })
    approved = bool(decision.get("approved")) if isinstance(decision, dict) else bool(decision)
    emit("approval", tool=task["tool"], approved=approved, approver=(decision or {}).get("approver") if isinstance(decision, dict) else None)
    return {"approvals": {**(state.get("approvals") or {}), index: approved}}


# --- datasets for python_analysis ----------------------------------------------------

def _incident_records_from_kb(state: AgentState) -> list[dict]:
    """Fallback dataset if the MCP incident source is unavailable: derive records from incident documents."""
    kb = get_knowledge_base()
    user = current_user(state)
    records = []
    for doc in kb.documents.values():
        m = doc.metadata
        if m["document_type"] != "incident" or m["access_level"] not in user.clearance:
            continue
        category = re.search(r"Root cause category:\s*([^.\n]+)", doc.body)
        severity = re.search(r"\b(SEV[1-3])\b", doc.body)
        service = next((t for t in m["tags"] if t.endswith("-service") or t in {"payment-gateway", "settlement-batch", "wallet-tokenization", "hr-portal"}), None)
        records.append({
            "id": m["doc_id"], "date": m["created_date"], "title": m["title"], "service": service,
            "severity": severity.group(1) if severity else None, "department": m["department"],
            "root_cause_category": category.group(1).strip() if category else None,
        })
    return records


def _dataset(state: AgentState, name: str) -> tuple[list[dict], str]:
    if name == "incidents":
        for r in reversed(state.get("tool_results") or []):
            if r["tool"] == "mcp_incident_records" and r["status"] == "ok" and isinstance(r["output"], list):
                return r["output"], "mcp"
        return _incident_records_from_kb(state), "knowledge_base_fallback"
    records = [{k: v for k, v in e.items() if k != "text"} for e in state.get("evidence") or []]
    return records, "evidence"


def template_analysis_code(question: str) -> str:
    q = question.lower()
    if "month" in q:
        key = 'r["date"][:7]'
    elif "severity" in q:
        key = 'r.get("severity")'
    elif "service" in q:
        key = 'r.get("service")'
    elif "department" in q:
        key = 'r.get("department")'
    else:
        key = 'r.get("root_cause_category")'
    return (
        f"counts = Counter({key} for r in records)\n"
        "result = {'total_records': len(records), 'breakdown': dict(counts.most_common())}\n"
    )


async def _analysis_code(question: str, records: list[dict]) -> tuple[str, str]:
    if not records:
        return "result = {'total_records': 0}", "template"
    sample = {k: v for k, v in records[0].items()}
    keys = sorted({k for r in records for k in r})
    try:
        code = await get_llm().complete(
            ANALYSIS_CODE_SYSTEM.format(keys=keys, sample=json.dumps(sample, default=str)[:800]),
            f"Question: {question}", fast=True, max_tokens=1000,
        )
        return re.sub(r"^```(?:python)?\s*|\s*```$", "", code.strip()), "llm"
    except LLMError:
        return template_analysis_code(question), "template"


@agent_node("tool_agent", on_error=advance_on_error)
async def tool_agent(state: AgentState) -> dict:
    task = current_task(state) or {}
    name = task.get("tool") or ""
    args = dict(task.get("args") or {})
    index = str(state.get("task_index", 0))
    approved = (state.get("approvals") or {}).get(index)
    update = {"task_index": state.get("task_index", 0) + 1, "tool_results": [], "degraded": [], "errors": []}

    if approved is False:
        emit("tool_call", tool=name, status="rejected_by_human")
        update["tool_results"].append(ToolResult(name, "rejected", error="Rejected by human approver.", args=args).as_dict())
        return update

    shared = {}
    if name == "python_analysis":
        question = state.get("standalone_question") or state["question"]
        records, origin = _dataset(state, args.get("dataset", "incidents"))
        shared[args.get("dataset", "incidents")] = records
        if not args.get("code"):
            args["code"], code_source = await _analysis_code(question, records)
            emit("agent_state", agent="tool_agent", message=f"analysis code generated ({code_source}) over {len(records)} records from {origin}", code=args["code"])
        if origin == "knowledge_base_fallback":
            update["degraded"].append("mcp_incidents->kb")

    result = await execute_tool(name, args, tool_context(state, approved=bool(approved), shared=shared))

    # Self-healing for generated analysis code: retry once with the deterministic template.
    if name == "python_analysis" and result.status in {"invalid", "error", "timeout"}:
        emit("agent_state", agent="tool_agent", message=f"analysis failed ({result.error}); retrying with template code")
        args["code"] = template_analysis_code(state.get("standalone_question") or state["question"])
        result = await execute_tool(name, args, tool_context(state, shared=shared))

    update["tool_results"].append(result.as_dict())
    if result.status in {"error", "timeout"}:
        update["errors"].append({"agent": "tool_agent", "tool": name, "error": result.error, "recoverable": True})
        if name.startswith("mcp_"):
            update["degraded"].append("mcp")
    return update

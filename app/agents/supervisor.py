"""Guard, memory-loading and supervisor nodes.

The supervisor turns a raw question into a validated plan:

    {"intent", "standalone_question", "filters", "tasks": [...]}

It asks the LLM first; the output is validated (known agents, known tools,
at most 4 tasks). If the LLM is unavailable or returns something invalid,
a deterministic keyword planner produces an equivalent plan, so routing is
never a single point of failure.
"""
from __future__ import annotations

import json
import re
from datetime import date

from pydantic import BaseModel, Field, ValidationError

from app.agents.common import agent_node, current_user
from app.agents.prompts import SECURITY_RULES, SUPERVISOR_SYSTEM, brand_preamble
from app.agents.state import AgentState
from app.config import get_settings
from app.errors import LLMError
from app.llm.client import get_llm
from app.memory.store import get_long_term_memory, session_store
from app.observability import emit
from app.security.guardrails import screen_user_input
from app.tools.registry import _REGISTRY, get_tool

AGENTS = {"retrieval", "research", "tools"}
INTENTS = {"chitchat", "knowledge_qa", "research", "analytics", "directory", "action", "admin", "out_of_scope"}
MAX_TASKS = 4


# --- guard -----------------------------------------------------------------------

@agent_node("guard_input")
async def guard_input(state: AgentState) -> dict:
    result = screen_user_input(state["question"])
    emit("guardrail", stage="input", **result.as_dict())
    update = {"guard": result.as_dict(), "question": result.text, "attempts": 0, "task_index": 0, "approvals": {}}
    if result.blocked:
        update["status"] = "blocked"
    return update


def route_after_guard(state: AgentState) -> str:
    return "respond" if state.get("status") == "blocked" else "load_memory"


# --- memory ----------------------------------------------------------------------

@agent_node("load_memory")
async def load_memory(state: AgentState) -> dict:
    session = session_store.get(state["session_id"], state["user_id"])
    long_term = get_long_term_memory()
    facts = long_term.facts(state["user_id"])
    recalled = long_term.recall(state["user_id"], state["question"], exclude_session_id=state["session_id"])
    emit(
        "memory", action="loaded", session_turns=len(session.turns), has_summary=bool(session.summary),
        user_facts=facts, recalled_interactions=[r["question"] for r in recalled],
    )
    return {
        "memory_context": session.as_prompt_context(),
        "user_facts": facts,
        "recalled": recalled,
        "recent_sources": session.recent_sources,
    }


# --- supervisor ------------------------------------------------------------------

class PlannedTask(BaseModel):
    agent: str
    tool: str | None = None
    args: dict | None = None
    reason: str = ""


class SupervisorPlan(BaseModel):
    intent: str
    standalone_question: str = Field(min_length=1)
    follow_up: bool = False
    filters: dict = Field(default_factory=dict)
    tasks: list[PlannedTask] = Field(default_factory=list)


def _tool_catalogue() -> str:
    return "\n".join(f"- {t.name}: {t.description} [{t.permission.value}]" for t in _REGISTRY.values())


def _sanitize_plan(plan: SupervisorPlan, flagged: bool) -> tuple[SupervisorPlan, list[str]]:
    notes = []
    intent = plan.intent if plan.intent in INTENTS else "knowledge_qa"
    tasks = []
    for t in plan.tasks[:MAX_TASKS]:
        if t.agent not in AGENTS:
            notes.append(f"dropped unknown agent '{t.agent}'")
            continue
        if t.agent == "tools":
            if not t.tool or get_tool(t.tool) is None:
                notes.append(f"dropped unknown tool '{t.tool}'")
                continue
            if flagged and t.tool != "knowledge_search":
                notes.append(f"dropped tool '{t.tool}' because the input was flagged as suspicious")
                continue
        tasks.append(t)
    if intent in {"knowledge_qa", "research"} and not tasks:
        tasks = [PlannedTask(agent="research" if intent == "research" else "retrieval", reason="default for intent")]
    flt = {k: v for k, v in (plan.filters or {}).items() if k in {"document_type", "department", "since", "until"} and v}
    return plan.model_copy(update={"intent": intent, "tasks": tasks, "filters": flt}), notes


async def _llm_plan(state: AgentState) -> SupervisorPlan:
    system = SUPERVISOR_SYSTEM.format(
        preamble=brand_preamble(), tools=_tool_catalogue(), today=date.today().isoformat(), security=SECURITY_RULES
    )
    user = (
        f"<memory>\n{state.get('memory_context') or '(no earlier turns)'}\n"
        f"Recently cited documents: {state.get('recent_sources') or []}\n</memory>\n"
        f"<user_question>{state['question']}</user_question>"
    )
    raw = await get_llm().complete_json(system, user, fast=True, max_tokens=1500)
    return SupervisorPlan.model_validate(raw)


@agent_node("supervisor")
async def supervisor(state: AgentState) -> dict:
    flagged = state.get("guard", {}).get("flagged", False)
    source = "llm"
    try:
        plan = await _llm_plan(state)
    except (LLMError, ValidationError) as exc:
        source = "heuristic"
        emit("agent_state", agent="supervisor", message=f"LLM planning unavailable ({type(exc).__name__}); using deterministic planner")
        plan = heuristic_plan(state["question"], state.get("recent_sources") or [], state.get("memory_context") or "")
    plan, notes = _sanitize_plan(plan, flagged)

    # Follow-up questions: pin a retrieval pass to documents cited in recent turns.
    if plan.follow_up and state.get("recent_sources"):
        for t in plan.tasks:
            if t.agent == "retrieval":
                t.args = {**(t.args or {}), "doc_ids": list(dict.fromkeys(s.split("#")[0] for s in state["recent_sources"]))}

    tasks = [t.model_dump() for t in plan.tasks]
    emit(
        "plan", source=source, intent=plan.intent, standalone_question=plan.standalone_question,
        filters=plan.filters, tasks=tasks, notes=notes, follow_up=plan.follow_up,
    )
    return {
        "intent": plan.intent,
        "standalone_question": plan.standalone_question,
        "filters": plan.filters,
        "plan": tasks,
        "task_index": 0,
    }


# --- deterministic fallback planner ---------------------------------------------

# Ordered most-specific first: in "incident severity policy" the head noun is "policy".
_DOC_TYPES = [
    (r"\bpolic(y|ies)\b|\bstandard\b", "policy"),
    (r"\brunbooks?\b|\bhow (do|to) (i )?(fix|mitigate|rotate|failover)", "runbook"),
    (r"\bspec(ification)?s?\b|\brequirements?\b", "product_spec"),
    (r"\bmeeting|minutes|review board|decisions?\b", "meeting_notes"),
    (r"\barchitecture\b|\bdesign\b|\bcomponents?\b", "architecture"),
    (r"\b(incident|outage|post-?mortem|failure|failed|failing)s?\b", "incident"),
]
# Sentences where users describe themselves ("I work in payments") must not become search filters.
_SELF_DESCRIPTION = re.compile(r"[^.?!]*\b(i work|i am|i'm|remember|i prefer)\b[^.?!]*[.?!]?", re.I)
_DEPARTMENTS = ["payments", "platform", "security", "hr", "cards", "retail-banking", "treasury"]


def _services() -> list[str]:
    try:
        return [s["name"] for s in json.loads(get_settings().enterprise_data_path.read_text())["services"]]
    except (OSError, KeyError, json.JSONDecodeError):
        return []


def _date_filters(q: str) -> dict:
    today = date.today()
    if "last year" in q or "previous year" in q:
        return {"since": f"{today.year - 1}-01-01", "until": f"{today.year - 1}-12-31"}
    if "this year" in q:
        return {"since": f"{today.year}-01-01"}
    if m := re.search(r"\b(20\d\d)\b", q):
        return {"since": f"{m.group(1)}-01-01", "until": f"{m.group(1)}-12-31"}
    if "past 12 months" in q or "last 12 months" in q:
        return {"since": today.replace(year=today.year - 1).isoformat()}
    return {}


def heuristic_plan(question: str, recent_sources: list[str], memory_context: str) -> SupervisorPlan:
    question = _SELF_DESCRIPTION.sub(" ", question).strip() or question
    q = question.lower()
    filters: dict = _date_filters(q)
    for pattern, doc_type in _DOC_TYPES:
        if re.search(pattern, q):
            filters["document_type"] = doc_type
            break
    department = next((d for d in _DEPARTMENTS if d in q), None)
    service = next((s for s in _services() if s in q), "")
    follow_up = bool(memory_context) and bool(re.search(r"\b(it|that|those|these|them|the (first|second|third|last) one|above|previous)\b", q))
    standalone_question = question
    if follow_up:
        # Without an LLM, resolve references by carrying the previous question's terms along.
        previous = re.findall(r"^User: (.+)$", memory_context, flags=re.M)
        if previous:
            standalone_question = f"{question} (context: {previous[-1]})"

    def plan(intent, tasks, standalone=standalone_question):
        return SupervisorPlan(intent=intent, standalone_question=standalone, follow_up=follow_up, filters=filters, tasks=tasks)

    if re.fullmatch(r"\s*(hi|hello|hey|thanks|thank you|good (morning|afternoon|evening))\W*\s*", q):
        return plan("chitchat", [])
    if re.search(r"\b(stock tips?|crypto|weather|poem|joke|lottery|sports?)\b", q) or re.search(r"\bshould i (buy|sell|invest)\b", q):
        return plan("out_of_scope", [])
    if "audit log" in q:
        return plan("admin", [PlannedTask(agent="tools", tool="admin_audit_log", args={"limit": 20})])
    if "reindex" in q or "rebuild the index" in q:
        return plan("admin", [PlannedTask(agent="tools", tool="admin_reindex", args={})])
    if "rate limit" in q:
        user = re.search(r"\b(viewer|analyst|admin)\b", q)
        return plan("admin", [PlannedTask(agent="tools", tool="admin_rate_limit_status", args={"user_id": user.group(1) if user else "viewer"})])
    if re.search(r"\b(create|open|raise|log)\b.{0,15}\bincident\b", q):
        severity = (re.search(r"\bsev ?([1-3])\b", q) or [None, "2"])[1]
        title = re.sub(r"^.*?incident\b[:\s-]*(for|about|:)?\s*", "", question, flags=re.I).strip() or "Reported via assistant"
        return plan("action", [PlannedTask(agent="tools", tool="mcp_create_incident",
                                           args={"title": title[:200] if len(title) >= 5 else f"Issue with {service or 'service'}",
                                                 "service": service or "unknown", "severity": f"SEV{severity}"})])
    if re.search(r"\bwho (owns|is the owner)\b|\bowner of\b|\bservice catalog\b|\bslo\b|\bdependenc", q):
        return plan("directory", [PlannedTask(agent="tools", tool="mcp_service_catalog", args={"name": service, "department": department or ""})])
    if re.search(r"\bon[- ]call\b|\bwho is\b|\bcontact\b|\bemail\b|\bemployee", q):
        return plan("directory", [PlannedTask(agent="tools", tool="mcp_employee_directory",
                                              args={"department": department or "", "on_call_only": bool(re.search(r"on[- ]call", q))})])
    if re.search(r"\bhow many\b|\bcount\b|\bper (month|service|severity)\b|\bbreakdown\b|\bstatistic|\bdistribution\b|\bmost (common|frequent)\b|\baverage\b", q):
        incident_args = {"since": filters.get("since", ""), "service": service}
        return plan("analytics", [
            PlannedTask(agent="tools", tool="mcp_incident_records", args=incident_args, reason="structured incident data"),
            PlannedTask(agent="tools", tool="python_analysis", args={"dataset": "incidents"}, reason="aggregate"),
        ])
    if re.search(r"\b(summari[sz]e|recurring|patterns?|trends?|across (all|the)|common (root )?causes?|all (the )?(outage|incident)s?|compare)\b", q):
        if filters.get("document_type") is None and re.search(r"outage|incident|failure", q):
            filters["document_type"] = "incident"
        return plan("research", [PlannedTask(agent="research", reason="multi-document investigation")])
    tasks = [PlannedTask(agent="retrieval", args={"department": department} if department else None)]
    return plan("knowledge_qa", tasks)


__all__ = ["guard_input", "route_after_guard", "load_memory", "supervisor", "heuristic_plan", "current_user"]

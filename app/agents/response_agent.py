"""Response agent, validator and memory writer.

Response
    Builds a spotlighted prompt (evidence in <document> tags, tool output in
    <tool_result> tags, memory in <memory>) and streams the answer token by
    token. If the LLM is unavailable it composes an *extractive* answer that
    is grounded by construction (quoted sentences + their chunk ids).

Validator
    Runs the output guardrails: hallucinated / missing citations, secret and
    PII leakage, system-prompt leakage, brand safety. A failing draft is sent
    back to the response agent once with concrete feedback; if it still fails,
    the extractive answer is used instead - the system prefers a plainer
    answer it can prove over a fluent one it cannot.

Memory writer
    Persists the validated turn into session and long-term memory.
"""
from __future__ import annotations

import json
import re

from app.agents.common import agent_node, current_user
from app.agents.prompts import RESPONSE_SYSTEM, SECURITY_RULES, brand_preamble
from app.agents.state import AgentState
from app.config import get_settings
from app.errors import LLMError
from app.llm.client import get_llm
from app.memory.store import Turn, get_long_term_memory, session_store
from app.observability import emit
from app.security.guardrails import CITATION_RE, brand_safe_refusal, validate_answer

MAX_DOCS_IN_PROMPT = 12
MAX_RETRIES = 1
RELEVANCE_FLOOR = 0.25  # below this reranked score, extractive mode treats a hit as noise

TOOL_LABELS = {
    "mcp_employee_directory": "the employee directory",
    "mcp_service_catalog": "the service catalog",
    "mcp_incident_records": "incident records",
    "mcp_create_incident": "incident creation",
    "python_analysis": "analytics tools",
    "admin_audit_log": "the audit log",
    "admin_reindex": "re-indexing",
    "admin_rate_limit_status": "rate-limit administration",
    "knowledge_search": "document search",
}


def _ranked_evidence(state: AgentState) -> list[dict]:
    evidence = state.get("evidence") or []
    return sorted(evidence, key=lambda e: e.get("rerank_score") or e.get("score") or 0, reverse=True)[:MAX_DOCS_IN_PROMPT]


def _build_prompt(state: AgentState) -> str:
    parts = []
    memory_bits = []
    if state.get("user_facts"):
        memory_bits.append("Known about this user: " + "; ".join(state["user_facts"]))
    if state.get("memory_context"):
        memory_bits.append(state["memory_context"])
    for r in state.get("recalled") or []:
        memory_bits.append(f"From a previous session - Q: {r['question']} A: {r['answer']}")
    if memory_bits:
        parts.append("<memory>\n" + "\n\n".join(memory_bits) + "\n</memory>")

    for e in _ranked_evidence(state):
        parts.append(
            f'<document id="{e["chunk_id"]}" title="{e.get("title")}" type="{e.get("document_type")}" '
            f'date="{e.get("created_date")}">\n{e["text"]}\n</document>'
        )
    research = state.get("research")
    if research:
        compact = {k: research.get(k) for k in ("summary", "themes", "notable", "findings")}
        parts.append(f'<tool_result name="research_agent">\n{json.dumps(compact, default=str)[:8000]}\n</tool_result>')
    for r in state.get("tool_results") or []:
        body = {"status": r["status"], "error": r.get("error"), "output": r.get("output")}
        parts.append(f'<tool_result name="{r["tool"]}">\n{json.dumps(body, default=str)[:4000]}\n</tool_result>')
    for err in state.get("errors") or []:
        parts.append(f"<tool_result name=\"system\">Component '{err.get('agent')}' failed: {err.get('error')}</tool_result>")

    user = current_user(state)
    parts.append(f"User role: {user.role.value}. Intent: {state.get('intent')}.")
    if state.get("validator_feedback"):
        parts.append(f"Your previous draft was rejected by the validator: {state['validator_feedback']}. Fix these issues.")
    parts.append(f"<user_question>{state.get('standalone_question') or state['question']}</user_question>")
    return "\n\n".join(parts)


def _first_sentences(text: str, n: int = 2) -> str:
    lines = text.splitlines()[1:] or text.splitlines()  # drop the "Title - Section" header line
    body = re.sub(r"\s+", " ", " ".join(line for line in lines if not line.startswith("#"))).strip()
    return " ".join(re.split(r"(?<=[.!?])\s", body)[:n])


def extractive_answer(state: AgentState) -> str:
    """Grounded answer assembled without an LLM."""
    lines: list[str] = []
    cited_documents = False  # decides which "How I answered" footer is truthful
    user = current_user(state)

    for r in state.get("tool_results") or []:
        label = TOOL_LABELS.get(r["tool"], r["tool"])
        if r["status"] == "denied":
            lines.append(f"Your role ({user.role.value}) does not have access to {label}.")
        elif r["status"] == "rejected":
            lines.append(f"The request to use {label} was not approved, so nothing was changed.")
        elif r["status"] in {"error", "timeout"}:
            lines.append(f"{label.capitalize()} is temporarily unavailable ({r['status']}).")
        elif r["status"] == "ok" and r["tool"] != "knowledge_search":
            output = r["output"]
            if r["tool"] == "python_analysis":
                output = output.get("result")
            lines.append(f"**Result from {label}:**\n```\n{json.dumps(output, indent=1, default=str)[:1500]}\n```")

    research = state.get("research")
    if research:
        chunk_for_doc = {}
        for f in research.get("findings", []):
            if f.get("chunk_ids"):
                chunk_for_doc[f["doc_id"]] = f["chunk_ids"][0]
        lines.append(research.get("summary", ""))
        cited_documents = bool(chunk_for_doc)
        for t in research.get("themes", [])[:6]:
            cites = " ".join(f"[{chunk_for_doc[d]}]" for d in t.get("doc_ids", []) if d in chunk_for_doc)
            lines.append(f"- **{t['label']}** - {t['count']} document(s) {cites}")
    elif state.get("evidence") and state.get("intent") in {"knowledge_qa", "research", None}:
        ranked = _ranked_evidence(state)
        best = ranked[0].get("rerank_score") or ranked[0].get("score") or 0
        relevant = [e for e in ranked if (e.get("rerank_score") or e.get("score") or 0) >= max(RELEVANCE_FLOOR, 0.6 * best)]
        if relevant:
            lines.append("Here is what I found in our internal documents:")
            cited_documents = True
        for e in relevant[:3]:
            lines.append(f"- **{e['title']}** ({e.get('section')}): {_first_sentences(e['text'])} [{e['chunk_id']}]")

    if not lines:
        lines.append("I couldn't find information about that in the documents you have access to.")
    if cited_documents:
        lines.append("\n_How I answered: extracted directly from the cited sources (language model unavailable or answer could not be verified)._")
    else:
        lines.append("\n_How I answered: composed from tool results and permission checks, without the language model._")
    return "\n".join(line for line in lines if line)


def _canned(state: AgentState) -> str | None:
    if state.get("status") == "blocked":
        return brand_safe_refusal("injection")
    intent = state.get("intent")
    if intent == "out_of_scope":
        return brand_safe_refusal("out_of_scope")
    return None


@agent_node("response_agent")
async def response_agent(state: AgentState) -> dict:
    canned = _canned(state)
    if canned:
        emit("token", delta=canned)
        return {"draft": canned}

    if state.get("intent") == "chitchat":
        user = current_user(state)
        s = get_settings()
        text = (f"Hello {user.name.split()[0]}! I'm {s.assistant_name}, {s.brand_name}'s knowledge assistant. I can search our "
                "policies, architecture documents, runbooks, incident reports, product specs and meeting notes. What would you like to know?")
        emit("token", delta=text)
        return {"draft": text}

    llm = get_llm()
    attempts = state.get("attempts", 0)
    emit("agent_state", agent="response_agent", message="generating answer" if attempts == 0 else "regenerating after validation feedback")
    system = RESPONSE_SYSTEM.format(preamble=brand_preamble(), security=SECURITY_RULES)
    chunks: list[str] = []
    try:
        async for delta in llm.stream(system, [{"role": "user", "content": _build_prompt(state)}]):
            chunks.append(delta)
            emit("token", delta=delta, attempt=attempts)
        draft = "".join(chunks)
        degraded = []
    except LLMError as exc:
        emit("agent_state", agent="response_agent", message=f"LLM unavailable ({exc.message}); composing extractive answer")
        draft = extractive_answer(state)
        emit("token", delta=draft, attempt=attempts, reset=bool(chunks))
        degraded = ["llm"]
    return {"draft": draft, "attempts": attempts + 1, "degraded": degraded}


@agent_node("validator")
async def validator(state: AgentState) -> dict:
    draft = state.get("draft", "")
    if state.get("status") == "blocked" or state.get("intent") in {"out_of_scope", "chitchat"}:
        emit("validation", ok=True, issues=[], note="canned response")
        return {"answer": draft, "validation": {"ok": True, "issues": []}, "citations": [], "status": state.get("status") or "answered"}

    evidence = {e["chunk_id"]: e for e in state.get("evidence") or []}
    requires_citations = bool(evidence) and state.get("intent") in {"knowledge_qa", "research"}
    result = validate_answer(draft, set(evidence), requires_citations=requires_citations)
    emit("validation", **result.as_dict(), attempt=state.get("attempts", 0))

    if not result.ok and result.retry_recommended and state.get("attempts", 0) <= MAX_RETRIES and get_llm().available:
        return {"validator_feedback": "; ".join(result.issues), "validation": result.as_dict(), "status": "retry"}

    answer = result.answer
    final_validation = result.as_dict()
    if not result.ok:
        # Fall back to an answer that is grounded by construction.
        answer = extractive_answer(state)
        final_validation = {**validate_answer(answer, set(evidence), requires_citations=False).as_dict(), "replaced_unverified_answer": True}
        emit("validation", **final_validation, note="replaced with extractive answer")

    cited = list(dict.fromkeys(CITATION_RE.findall(answer)))
    citations = [
        {k: evidence[c].get(k) for k in ("chunk_id", "doc_id", "title", "section", "document_type", "created_date", "access_level")}
        for c in cited if c in evidence
    ]
    return {"answer": answer, "validation": final_validation, "citations": citations, "status": "answered"}


def route_after_validation(state: AgentState) -> str:
    if state.get("status") == "retry":
        return "respond"
    if state.get("status") == "blocked":
        return "end"
    return "update_memory"


@agent_node("update_memory")
async def update_memory(state: AgentState) -> dict:
    sources = [c["chunk_id"] for c in state.get("citations") or []]
    session = session_store.get(state["session_id"], state["user_id"])
    session_update = session.add_turn(Turn(state["question"], state.get("answer", ""), sources))
    long_term_update = get_long_term_memory().remember(state["user_id"], state["session_id"], state["question"], state.get("answer", ""), sources)
    emit("memory", action="updated", **session_update, **long_term_update, sources=sources)
    return {}

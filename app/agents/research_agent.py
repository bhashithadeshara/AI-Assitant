"""Research agent - a simplified Recursive Language Model (RLM).

Instead of stuffing whole documents into one context window, the agent:

  1. **Explores** the collection through metadata only (`collection_overview`).
  2. **Generates a Python search plan** (LLM) - see `RESEARCH_PLAN_SYSTEM`.
     The plan is validated by the AST sandbox and falls back to a
     deterministic template plan if generation fails.
  3. **Decomposes** work: the plan searches, filters by topic/date and
     splits documents into batches.
  4. **Retrieves targeted sections** (e.g. only "Root Cause") per document.
  5. **Calls sub-agents recursively**: each batch is analysed by a sub-agent;
     a batch whose text exceeds the per-call budget is split in half and each
     half analysed by a deeper sub-agent (bounded by `rlm_max_depth`).
  6. **Aggregates** per-document findings with a synthesis sub-agent.

Every step is emitted as an `rlm` event so the plan, batches, recursion depth
and aggregation are visible in the UI and in LangSmith.
"""
from __future__ import annotations

import asyncio
import json
import re
from collections import Counter, defaultdict

from app.agents.common import advance_on_error, agent_node, chunk_to_evidence, current_user
from app.agents.prompts import AGGREGATE_SYSTEM, ANALYZE_SYSTEM, RESEARCH_PLAN_SYSTEM, SECURITY_RULES
from app.agents.state import AgentState
from app.config import get_settings
from app.errors import LLMError
from app.llm.client import get_llm
from app.observability import emit, traceable
from app.retrieval.documents import Chunk
from app.retrieval.knowledge_base import get_knowledge_base
from app.security.guardrails import sanitize_chunk
from app.tools.sandbox import run_plan_sync

DEFAULT_SECTIONS = ["Summary", "Root Cause", "Impact", "Corrective Actions", "Discussion", "Decisions", "Overview"]


class ResearchRun:
    """Holds per-run state for the plan API and collects the evidence the sub-agents read."""

    def __init__(self, state: AgentState, loop: asyncio.AbstractEventLoop):
        self.state = state
        self.loop = loop
        self.user = current_user(state)
        self.kb = get_knowledge_base()
        self.settings = get_settings()
        self.llm = get_llm()
        self.read_chunks: dict[str, Chunk] = {}
        self.sub_agent_calls = 0
        self.max_depth_reached = 0

    # --- bridge: the plan runs in a worker thread; agent functions are async ----
    def _sync(self, coro, timeout: float = 180):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout=timeout)

    def api(self) -> dict:
        return {
            "search": lambda query, filters=None, top_k=20: self._sync(self.search(query, filters, top_k)),
            "batch": lambda items, size=None: [list(items)[i : i + (size or self.settings.rlm_batch_size)] for i in range(0, len(items), size or self.settings.rlm_batch_size)],
            "analyze_batches": lambda batches, instruction, sections=None: self._sync(self.analyze_batches(batches, instruction, sections)),
            "aggregate": lambda findings, instruction: self._sync(self.aggregate(findings, instruction)),
            "log": lambda message: emit("rlm", step="log", message=str(message)[:300]),
        }

    # --- step: search ------------------------------------------------------------
    async def search(self, query: str, filters: dict | None, top_k: int) -> list[dict]:
        top_k = max(1, min(int(top_k), self.settings.rlm_max_docs))
        result = await self.kb.search(query, clearance=self.user.clearance, filters=filters, top_k=min(60, top_k * 3))
        docs: dict[str, dict] = {}
        for e in result["evidence"]:
            current = docs.get(e["doc_id"])
            score = e.get("rerank_score") or e["score"]
            if current is None or score > current["score"]:
                docs[e["doc_id"]] = {
                    "doc_id": e["doc_id"], "title": e["title"], "document_type": e["document_type"],
                    "department": e["department"], "created_date": e["created_date"], "score": round(score, 3),
                }
        hits = sorted(docs.values(), key=lambda d: d["score"], reverse=True)[:top_k]
        emit("rlm", step="search", query=query, filters=filters, documents=[d["doc_id"] for d in hits])
        return hits

    # --- step: recursive analysis ---------------------------------------------------
    async def analyze_batches(self, batches: list[list[dict]], instruction: str, sections: list[str] | None) -> list[dict]:
        batches = [b for b in batches if b]
        emit("rlm", step="decompose", batches=len(batches), sizes=[len(b) for b in batches])
        results = await asyncio.gather(*(self._analyze(b, instruction, sections, depth=1, label=f"batch-{i + 1}") for i, b in enumerate(batches)))
        return [finding for batch in results for finding in batch]

    def _load_sections(self, docs: list[dict], sections: list[str] | None) -> list[Chunk]:
        chunks = []
        for d in docs:
            for chunk in self.kb.get_document_sections(d["doc_id"], self.user.clearance, sections or DEFAULT_SECTIONS):
                clean, _ = sanitize_chunk(chunk.text)
                chunk = Chunk(chunk.chunk_id, chunk.doc_id, clean, chunk.metadata)
                self.read_chunks[chunk.chunk_id] = chunk
                chunks.append(chunk)
        return chunks

    @traceable(run_type="chain", name="rlm_sub_agent")
    async def _analyze(self, docs: list[dict], instruction: str, sections: list[str] | None, depth: int, label: str) -> list[dict]:
        chunks = self._load_sections(docs, sections)
        size = sum(len(c.text) for c in chunks)
        self.max_depth_reached = max(self.max_depth_reached, depth)

        if size > self.settings.rlm_max_chars_per_call and len(docs) > 1 and depth < self.settings.rlm_max_depth:
            mid = len(docs) // 2
            emit("rlm", step="recurse", label=label, depth=depth, reason=f"{size} chars > budget", split=[len(docs[:mid]), len(docs[mid:])])
            left, right = await asyncio.gather(
                self._analyze(docs[:mid], instruction, sections, depth + 1, f"{label}.a"),
                self._analyze(docs[mid:], instruction, sections, depth + 1, f"{label}.b"),
            )
            return left + right

        self.sub_agent_calls += 1
        emit("rlm", step="sub_agent", label=label, depth=depth, documents=[d["doc_id"] for d in docs], chars=size)
        excerpt = "\n\n".join(f'<document id="{c.chunk_id}" doc="{c.doc_id}" date="{c.metadata.get("created_date")}">\n{c.text}\n</document>' for c in chunks)
        try:
            raw = await self.llm.complete_json(
                ANALYZE_SYSTEM.format(security=SECURITY_RULES), f"Instruction: {instruction}\n\n{excerpt}", fast=True, max_tokens=3000
            )
            findings = raw if isinstance(raw, list) else raw.get("findings", [])
            known = {d["doc_id"] for d in docs}
            findings = [f for f in findings if isinstance(f, dict) and f.get("doc_id") in known]
            if not findings:
                raise LLMError("sub-agent returned no usable findings")
        except LLMError:
            findings = [extractive_finding(d, [c for c in chunks if c.doc_id == d["doc_id"]]) for d in docs]
        return findings

    # --- step: aggregate ---------------------------------------------------------------
    @traceable(run_type="chain", name="rlm_aggregate")
    async def aggregate(self, findings: list[dict], instruction: str) -> dict:
        emit("rlm", step="aggregate", findings=len(findings))
        try:
            payload = json.dumps(findings, default=str)[:20000]
            result = await self.llm.complete_json(
                AGGREGATE_SYSTEM.format(security=SECURITY_RULES),
                f"Instruction: {instruction}\n<findings>{payload}</findings>", fast=False, max_tokens=4000,
            )
            if not isinstance(result, dict) or "themes" not in result:
                raise LLMError("aggregator returned an unexpected shape")
        except LLMError:
            result = extractive_aggregate(findings)
        result["findings"] = findings
        return result


def extractive_finding(doc: dict, chunks: list[Chunk]) -> dict:
    """Deterministic sub-agent used when the LLM is unavailable."""
    text = "\n".join(c.text for c in chunks)
    category = re.search(r"Root cause category:\s*([^.\n]+)", text)
    summary_chunk = next((c for c in chunks if c.metadata.get("section") == "Summary"), chunks[0] if chunks else None)
    cause_chunk = next((c for c in chunks if c.metadata.get("section") == "Root Cause"), summary_chunk)
    body = (cause_chunk.text.split("\n", 2)[-1] if cause_chunk else "").replace("\n", " ")
    first_sentences = " ".join(re.split(r"(?<=[.!?])\s", body)[:2])
    return {
        "doc_id": doc["doc_id"], "title": doc.get("title"), "date": doc.get("created_date"),
        "chunk_ids": [c.chunk_id for c in (cause_chunk, summary_chunk) if c],
        "finding": first_sentences[:400], "category": category.group(1).strip() if category else None, "details": {},
    }


def extractive_aggregate(findings: list[dict]) -> dict:
    groups: dict[str, list[str]] = defaultdict(list)
    for f in findings:
        groups[f.get("category") or "Uncategorised"].append(f["doc_id"])
    counts = Counter({k: len(v) for k, v in groups.items()})
    themes = [{"label": k, "count": n, "doc_ids": groups[k], "explanation": ""} for k, n in counts.most_common()]
    recurring = [t["label"] for t in themes if t["count"] > 1]
    return {
        "summary": f"Analysed {len(findings)} documents; recurring themes: {', '.join(recurring) or 'none'}.",
        "themes": themes, "notable": [],
    }


def fallback_plan(question: str, filters: dict) -> str:
    """Deterministic plan with the same shape an LLM plan has."""
    search_filters: dict = {}
    if filters.get("document_type"):
        search_filters["document_type"] = filters["document_type"]
    date_range = {}
    if filters.get("since"):
        date_range["$gte"] = int(filters["since"].replace("-", ""))
    if filters.get("until"):
        date_range["$lte"] = int(filters["until"].replace("-", ""))
    if date_range:
        search_filters["created_ts"] = date_range
    topic = re.sub(r"\b(summari[sz]e|all|identify|and|the|during|last year|related to)\b", " ", question, flags=re.I)
    topic = re.sub(r"\s+", " ", topic).strip()
    department_line = ""
    if re.search(r"\bpayment", question, re.I):
        department_line = 'docs = [d for d in docs if d["department"] == "payments"]\n'
    return (
        f"docs = search({topic!r}, filters={search_filters!r}, top_k=30)\n"
        f"{department_line}"
        'log(f"{len(docs)} relevant documents after topic filtering")\n'
        "findings = analyze_batches(batch(docs), "
        f"{('Extract the date, affected service, impact and root cause for: ' + question)!r}, "
        'sections=["Summary", "Root Cause", "Impact", "Corrective Actions"])\n'
        f"result = aggregate(findings, {question!r})\n"
    )


async def generate_plan(question: str, overview: dict) -> str:
    system = RESEARCH_PLAN_SYSTEM.format(
        overview=json.dumps(overview, indent=1), batch_size=get_settings().rlm_batch_size, security=SECURITY_RULES
    )
    code = await get_llm().complete(system, f"<user_question>{question}</user_question>", fast=True, max_tokens=1500)
    return re.sub(r"^```(?:python)?\s*|\s*```$", "", code.strip())


@agent_node("research_agent", on_error=advance_on_error)
async def research_agent(state: AgentState) -> dict:
    question = state.get("standalone_question") or state["question"]
    run = ResearchRun(state, asyncio.get_running_loop())

    overview = run.kb.collection_overview(run.user.clearance)
    emit("rlm", step="explore", overview=overview)

    plan_source = "llm"
    try:
        code = await generate_plan(question, overview)
    except LLMError:
        plan_source, code = "template", fallback_plan(question, state.get("filters") or {})
    emit("rlm", step="plan", source=plan_source, code=code)

    try:
        namespace = await asyncio.to_thread(run_plan_sync, code, run.api())
    except Exception as exc:  # generated code is untrusted; any failure (incl. GuardrailViolation) -> safe template
        if plan_source == "template":
            raise
        emit("rlm", step="plan_rejected", error=f"{type(exc).__name__}: {exc}"[:300], fallback="template plan")
        code = fallback_plan(question, state.get("filters") or {})
        emit("rlm", step="plan", source="template", code=code)
        namespace = await asyncio.to_thread(run_plan_sync, code, run.api())

    result = namespace.get("result")
    if not isinstance(result, dict):
        result = {"summary": str(result)[:2000], "themes": [], "findings": []}
    stats = {"sub_agent_calls": run.sub_agent_calls, "max_depth": run.max_depth_reached, "documents_read": len({c.doc_id for c in run.read_chunks.values()})}
    emit("rlm", step="done", **stats, themes=[(t.get("label"), t.get("count")) for t in result.get("themes", [])])

    return {
        "research": {**result, "plan": code, "plan_source": plan_source, "stats": stats},
        "evidence": [chunk_to_evidence(c, 0.5) for c in run.read_chunks.values()],
        "task_index": state.get("task_index", 0) + 1,
    }

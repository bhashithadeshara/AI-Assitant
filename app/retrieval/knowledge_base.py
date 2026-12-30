"""Knowledge base: ingestion + hybrid search with access control and reranking.

Search pipeline (each step is visible in the Agent Activity panel and LangSmith):

    query ──► encode (dense + BM25 sparse)
          ──► ACL filter injected from the caller's role (never from the LLM)
          ──► parallel fan-out over allowed namespaces (async gather)
          ──► hybrid score  = α·dense + (1-α)·sparse
          ──► rerank top candidates (Pinecone reranker or local lexical reranker)
          ──► sanitise chunks (indirect prompt-injection quarantine)
          ──► top-k evidence with document attribution

If Pinecone fails, the same query is served from the in-memory hybrid index
and the result is marked `degraded=True`.
"""
from __future__ import annotations

import asyncio
from collections import Counter

from app.config import get_settings
from app.errors import CircuitOpenError, VectorStoreError
from app.logging_setup import get_logger
from app.observability import emit, traceable
from app.resilience import BREAKERS
from app.retrieval.documents import Chunk, Document, load_corpus
from app.retrieval.encoders import BM25Encoder, HashingEmbedder, PineconeEmbedder, tokenize
from app.retrieval.stores import LocalHybridStore, PineconeHybridStore, ScoredChunk
from app.security.guardrails import sanitize_chunk

log = get_logger(__name__)

# Enterprise glossary used for query expansion: employees ask with acronyms,
# documents spell terms out (and vice versa). Expansion helps BM25 and the local embedder.
GLOSSARY = {
    "mfa": "multi-factor authentication", "2fa": "multi-factor authentication", "sso": "single sign-on",
    "pam": "privileged access management", "cbs": "core banking system", "mtls": "mutual tls certificate",
    "tls": "certificate", "sev1": "severity critical outage", "rca": "root cause", "slo": "service level objective",
    "db": "database", "k8s": "kubernetes", "fx": "foreign exchange treasury", "pan": "card number",
}


def expand_query(query: str) -> str:
    extra = [GLOSSARY[t] for t in dict.fromkeys(w.strip("?.,!:;()").lower() for w in query.split()) if t in GLOSSARY]
    return f"{query} {' '.join(extra)}" if extra else query


# Fields the LLM-generated filter may set. `access_level` is deliberately absent:
# it is always derived from the authenticated user.
FILTERABLE_FIELDS = {"department", "document_type", "created_ts", "tags", "doc_id"}


class KnowledgeBase:
    def __init__(self) -> None:
        self.settings = get_settings()
        self.bm25 = BM25Encoder()
        self.local_embedder = HashingEmbedder(self.settings.local_embed_dim)
        self.local = LocalHybridStore()
        self.remote: PineconeHybridStore | None = None
        self.remote_embedder: PineconeEmbedder | None = None
        self.documents: dict[str, Document] = {}
        self.chunks: dict[str, Chunk] = {}

    # --- ingestion -------------------------------------------------------------
    async def build(self, *, push_remote: bool = False) -> dict:
        documents, chunks = load_corpus(self.settings.docs_dir)
        self.documents = {d.doc_id: d for d in documents}
        self.chunks = {c.chunk_id: c for c in chunks}
        self.bm25 = BM25Encoder().fit([c.text for c in chunks])
        self.local = LocalHybridStore()

        texts = [c.text for c in chunks]
        sparse = [self.bm25.encode_document(t) for t in texts]
        local_dense = await self.local_embedder.embed(texts)
        by_ns: dict[str, list] = {}
        for chunk, d, s in zip(chunks, local_dense, sparse):
            by_ns.setdefault(chunk.metadata["department"], []).append((chunk, d, s))
        for ns, items in by_ns.items():
            await self.local.upsert(ns, items)

        self._connect_remote()
        if push_remote and self.remote:
            remote_dense = await self.remote_embedder.embed(texts)
            remote_items: dict[str, list] = {}
            for chunk, d, s in zip(chunks, remote_dense, sparse):
                remote_items.setdefault(chunk.metadata["department"], []).append((chunk, d, s))
            await asyncio.gather(*(self.remote.upsert(ns, items) for ns, items in remote_items.items()))

        stats = {"documents": len(documents), "chunks": len(chunks), "namespaces": sorted(by_ns), "remote": bool(self.remote)}
        log.info("knowledge_base_built", **stats)
        return stats

    def _connect_remote(self) -> None:
        if not self.settings.pinecone_api_key or self.remote is not None:
            return
        try:
            from pinecone import Pinecone

            pc = Pinecone(api_key=self.settings.pinecone_api_key)
            self.remote_embedder = PineconeEmbedder(pc, self.settings.pinecone_embed_model)
            self.remote = PineconeHybridStore(pc, self.settings.pinecone_index, dimension=1024)
            self._pc = pc
        except Exception as exc:
            log.warning("pinecone_unavailable_at_startup", error=str(exc))
            self.remote = None

    # --- search ----------------------------------------------------------------
    def build_filter(self, clearance: list[str], requested: dict | None) -> dict:
        safe = {k: v for k, v in (requested or {}).items() if k in FILTERABLE_FIELDS}
        return {**safe, "access_level": {"$in": clearance}}

    @traceable(run_type="retriever", name="hybrid_search")
    async def search(
        self,
        query: str,
        *,
        clearance: list[str],
        filters: dict | None = None,
        namespaces: list[str] | None = None,
        top_k: int | None = None,
    ) -> dict:
        s = self.settings
        top_k = top_k or s.retrieval_top_k
        pool = max(s.retrieval_candidates, top_k * 3)  # candidates per namespace before reranking
        flt = self.build_filter(clearance, filters)
        all_ns = await self.local.namespaces()
        target_ns = [n for n in (namespaces or all_ns) if n in all_ns] or all_ns
        query = expand_query(query)
        sparse_q = self.bm25.encode_query(query, normalize=True)

        emit("retrieval", status="searching", query=query, namespaces=target_ns, filter=flt, alpha=s.hybrid_alpha)

        degraded, backend = False, "local"
        results: list[ScoredChunk] = []
        if self.remote is not None:
            try:
                results = await BREAKERS["vector"].call(self._query_remote(query, sparse_q, target_ns, flt, pool))
                backend = "pinecone"
            except (VectorStoreError, CircuitOpenError) as exc:
                degraded = True
                emit("retrieval", status="degraded", reason=str(exc), fallback="local_hybrid_index")
        elif s.fault("vector"):
            # Make the fault-injection demo visible even when Pinecone isn't configured.
            degraded = True
            emit("retrieval", status="degraded", reason="Vector DB failure injected", fallback="local_hybrid_index")
        if not results:
            results = await self._query_local(query, sparse_q, target_ns, flt, pool)

        # Fuse namespaces, dedupe, rerank.
        results.sort(key=lambda r: r.score, reverse=True)
        candidates = results[:pool]
        reranked = await self._rerank(query, candidates)
        top = reranked[:top_k]

        quarantined = 0
        for r in top:
            clean, modified = sanitize_chunk(r.chunk.text)
            if modified:
                quarantined += 1
                r.chunk = Chunk(r.chunk.chunk_id, r.chunk.doc_id, clean, r.chunk.metadata)
                r.sanitized = True

        evidence = [r.to_evidence() for r in top]
        emit(
            "retrieval",
            status="done",
            backend=backend,
            degraded=degraded,
            candidates=len(results),
            returned=len(evidence),
            quarantined_chunks=quarantined,
            top=[{"chunk_id": e["chunk_id"], "title": e["title"], "score": e["score"]} for e in evidence[:5]],
        )
        return {"evidence": evidence, "backend": backend, "degraded": degraded, "filter": flt}

    async def _query_remote(self, query, sparse_q, namespaces, flt, pool) -> list[ScoredChunk]:
        (dense_q,) = await self.remote_embedder.embed([query], is_query=True)
        per_ns = await asyncio.gather(
            *(
                self.remote.query(ns, dense_q, sparse_q, top_k=pool, alpha=self.settings.hybrid_alpha, filter=flt)
                for ns in namespaces
            )
        )
        return [r for batch in per_ns for r in batch]

    async def _query_local(self, query, sparse_q, namespaces, flt, pool) -> list[ScoredChunk]:
        (dense_q,) = await self.local_embedder.embed([query], is_query=True)
        per_ns = await asyncio.gather(
            *(
                self.local.query(ns, dense_q, sparse_q, top_k=pool, alpha=self.settings.hybrid_alpha, filter=flt)
                for ns in namespaces
            )
        )
        return [r for batch in per_ns for r in batch]

    @traceable(run_type="chain", name="rerank")
    async def _rerank(self, query: str, candidates: list[ScoredChunk]) -> list[ScoredChunk]:
        if not candidates:
            return candidates
        if self.remote is not None and not self.settings.fault("vector"):
            try:
                result = await asyncio.to_thread(
                    self._pc.inference.rerank,
                    model=self.settings.pinecone_rerank_model,
                    query=query,
                    documents=[c.chunk.text for c in candidates],
                    top_n=len(candidates),
                )
                for item in result.data:
                    candidates[item.index].rerank_score = float(item.score)
                return sorted(candidates, key=lambda c: c.rerank_score or 0.0, reverse=True)
            except Exception as exc:
                log.warning("remote_rerank_failed", error=str(exc))
        return lexical_rerank(query, candidates)

    # --- exploration helpers used by the research agent (RLM) -----------------
    def collection_overview(self, clearance: list[str]) -> dict:
        """Metadata-only view of the corpus: lets an agent plan without reading documents."""
        visible = [d for d in self.documents.values() if d.metadata["access_level"] in clearance]
        return {
            "total_documents": len(visible),
            "by_document_type": dict(Counter(d.metadata["document_type"] for d in visible)),
            "by_department": dict(Counter(d.metadata["department"] for d in visible)),
            "date_range": [
                min((d.metadata["created_date"] for d in visible), default=None),
                max((d.metadata["created_date"] for d in visible), default=None),
            ],
            "filterable_fields": sorted(FILTERABLE_FIELDS),
        }

    def get_document_sections(self, doc_id: str, clearance: list[str], sections: list[str] | None = None) -> list[Chunk]:
        """Targeted section retrieval: fetch only named sections of a document."""
        doc = self.documents.get(doc_id)
        if doc is None or doc.metadata["access_level"] not in clearance:
            return []
        out = [c for c in self.chunks.values() if c.doc_id == doc_id]
        if sections:
            wanted = [s.lower() for s in sections]
            out = [c for c in out if any(w in c.metadata["section"].lower() for w in wanted)] or out
        return out


def lexical_rerank(query: str, candidates: list[ScoredChunk]) -> list[ScoredChunk]:
    """Cheap second-stage reranker: blends the first-stage score with query-term coverage
    and a title/section match bonus. Stands in for a cross-encoder when none is available."""
    q_terms = set(tokenize(query))
    for c in candidates:
        c_terms = set(tokenize(c.chunk.text))
        head_terms = set(tokenize(f"{c.chunk.metadata.get('title', '')} {c.chunk.metadata.get('section', '')}"))
        coverage = len(q_terms & c_terms) / len(q_terms) if q_terms else 0.0
        head = len(q_terms & head_terms) / len(q_terms) if q_terms else 0.0
        c.rerank_score = 0.55 * c.score + 0.3 * coverage + 0.15 * head
    return sorted(candidates, key=lambda c: c.rerank_score, reverse=True)


_kb: KnowledgeBase | None = None


def get_knowledge_base() -> KnowledgeBase:
    global _kb
    if _kb is None:
        _kb = KnowledgeBase()
    return _kb

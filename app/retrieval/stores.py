"""Vector stores with a common async interface.

Both stores:
  * partition data into **namespaces** (one per department),
  * support **metadata filters** using Pinecone's operator syntax
    (`$eq`, `$ne`, `$in`, `$nin`, `$gt`, `$gte`, `$lt`, `$lte`),
  * perform **hybrid** retrieval from a dense vector plus a BM25 sparse vector.

`PineconeHybridStore` is the production store. `LocalHybridStore` mirrors it
in memory; it is used offline, in tests, and as the automatic fallback when
Pinecone is unreachable.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Protocol

import numpy as np

from app.config import get_settings
from app.errors import VectorStoreError
from app.logging_setup import get_logger
from app.retrieval.documents import Chunk

log = get_logger(__name__)


@dataclass
class ScoredChunk:
    chunk: Chunk
    score: float
    dense_score: float | None = None
    sparse_score: float | None = None
    namespace: str = ""
    rerank_score: float | None = None
    sanitized: bool = False

    def to_evidence(self) -> dict:
        m = self.chunk.metadata
        return {
            "chunk_id": self.chunk.chunk_id,
            "doc_id": self.chunk.doc_id,
            "title": m.get("title"),
            "section": m.get("section"),
            "department": m.get("department"),
            "document_type": m.get("document_type"),
            "access_level": m.get("access_level"),
            "created_date": m.get("created_date"),
            "text": self.chunk.text,
            "score": round(self.score, 4),
            "dense_score": None if self.dense_score is None else round(self.dense_score, 4),
            "sparse_score": None if self.sparse_score is None else round(self.sparse_score, 4),
            "rerank_score": None if self.rerank_score is None else round(self.rerank_score, 4),
            "namespace": self.namespace,
            "sanitized": self.sanitized,
        }


class VectorStore(Protocol):
    name: str

    async def upsert(self, namespace: str, items: list[tuple[Chunk, np.ndarray, dict[int, float]]]) -> None: ...

    async def query(
        self, namespace: str, dense: np.ndarray, sparse: dict[int, float], *, top_k: int, alpha: float, filter: dict | None
    ) -> list[ScoredChunk]: ...

    async def namespaces(self) -> list[str]: ...


# --- metadata filter evaluation (local) ---------------------------------------

def matches_filter(metadata: dict, flt: dict | None) -> bool:
    if not flt:
        return True
    for key, cond in flt.items():
        if key == "$and":
            if not all(matches_filter(metadata, c) for c in cond):
                return False
            continue
        if key == "$or":
            if not any(matches_filter(metadata, c) for c in cond):
                return False
            continue
        value = metadata.get(key)
        if not isinstance(cond, dict):
            cond = {"$eq": cond}
        for op, target in cond.items():
            if isinstance(value, list) and op in ("$eq", "$in"):
                # list-valued metadata (tags): match if any element matches
                targets = target if isinstance(target, list) else [target]
                ok = any(v in targets for v in value)
            elif op == "$eq":
                ok = value == target
            elif op == "$ne":
                ok = value != target
            elif op == "$in":
                ok = value in target
            elif op == "$nin":
                ok = value not in target
            elif op in ("$gt", "$gte", "$lt", "$lte"):
                if value is None:
                    return False
                ok = {"$gt": value > target, "$gte": value >= target, "$lt": value < target, "$lte": value <= target}[op]
            else:
                raise VectorStoreError(f"Unsupported filter operator {op}")
            if not ok:
                return False
    return True


@dataclass
class _Record:
    chunk: Chunk
    dense: np.ndarray
    sparse: dict[int, float]


@dataclass
class LocalHybridStore:
    name: str = "local"
    _data: dict[str, list[_Record]] = field(default_factory=dict)

    async def upsert(self, namespace, items):
        records = self._data.setdefault(namespace, [])
        existing = {r.chunk.chunk_id: i for i, r in enumerate(records)}
        for chunk, dense, sparse in items:
            record = _Record(chunk, dense, sparse)
            if chunk.chunk_id in existing:
                records[existing[chunk.chunk_id]] = record
            else:
                records.append(record)

    async def query(self, namespace, dense, sparse, *, top_k, alpha, filter):
        candidates = [r for r in self._data.get(namespace, []) if matches_filter(r.chunk.metadata, filter)]
        if not candidates:
            return []
        dense_scores = np.clip(np.array([float(np.dot(r.dense, dense)) for r in candidates]), 0.0, 1.0)
        sparse_scores = np.array([sum(w * r.sparse.get(t, 0.0) for t, w in sparse.items()) for r in candidates])
        # Hybrid ranking: both signals are already on a [0,1] scale (cosine of unit vectors,
        # and a BM25 query vector normalised by its maximum attainable score), so a convex
        # combination is comparable across namespaces - the same maths Pinecone applies.
        fused = alpha * dense_scores + (1 - alpha) * sparse_scores
        order = np.argsort(-fused)[:top_k]
        return [
            ScoredChunk(candidates[i].chunk, float(fused[i]), float(dense_scores[i]), float(sparse_scores[i]), namespace)
            for i in order
            if sparse_scores[i] > 0 or dense_scores[i] > 0.05
        ]

    async def namespaces(self):
        return sorted(self._data)

    def all_chunks(self) -> list[Chunk]:
        return [r.chunk for records in self._data.values() for r in records]


class PineconeHybridStore:
    """Single dotproduct index holding dense + sparse values; one namespace per department."""

    name = "pinecone"

    def __init__(self, pc, index_name: str, dimension: int):
        settings = get_settings()
        self.pc = pc
        if not pc.has_index(index_name):
            from pinecone import ServerlessSpec

            log.info("pinecone_create_index", index=index_name, dimension=dimension)
            pc.create_index(
                name=index_name,
                dimension=dimension,
                metric="dotproduct",  # required for hybrid dense+sparse queries
                spec=ServerlessSpec(cloud=settings.pinecone_cloud, region=settings.pinecone_region),
            )
        self.index = pc.Index(index_name)

    async def _run(self, fn, *args, **kwargs):
        if get_settings().fault("vector"):
            raise VectorStoreError("Vector DB failure injected (FAULT_INJECT=vector).")
        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        except Exception as exc:  # the SDK raises many transport-specific types
            raise VectorStoreError(f"Pinecone call failed: {type(exc).__name__}: {exc}") from exc

    async def upsert(self, namespace, items):
        vectors = []
        for chunk, dense, sparse in items:
            meta = {k: v for k, v in chunk.metadata.items() if v is not None}
            meta["text"] = chunk.text
            vectors.append(
                {
                    "id": chunk.chunk_id,
                    "values": dense.tolist(),
                    "sparse_values": {"indices": list(sparse.keys()), "values": list(sparse.values())},
                    "metadata": meta,
                }
            )
        for start in range(0, len(vectors), 100):
            await self._run(self.index.upsert, vectors=vectors[start : start + 100], namespace=namespace)

    async def query(self, namespace, dense, sparse, *, top_k, alpha, filter):
        # Pinecone ranks by dot(dense) + dot(sparse); scaling the two vectors by
        # alpha / (1 - alpha) turns that into the same convex combination as the local store.
        result = await self._run(
            self.index.query,
            namespace=namespace,
            vector=(dense * alpha).tolist(),
            sparse_vector={"indices": list(sparse.keys()), "values": [v * (1 - alpha) for v in sparse.values()]},
            top_k=top_k,
            filter=filter or None,
            include_metadata=True,
        )
        out = []
        for match in result.get("matches", []):
            meta = dict(match["metadata"])
            text = meta.pop("text", "")
            chunk = Chunk(match["id"], meta.get("doc_id", match["id"].split("#")[0]), text, meta)
            out.append(ScoredChunk(chunk, float(match["score"]), namespace=namespace))
        return out

    async def namespaces(self):
        stats = await self._run(self.index.describe_index_stats)
        return sorted(stats.get("namespaces", {}).keys())

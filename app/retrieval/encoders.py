"""Dense and sparse encoders.

Sparse (BM25)
    `BM25Encoder` turns text into a sparse vector of hashed term ids. Documents
    get BM25 term-frequency-saturated weights; queries get IDF weights. The
    dot product of the two is exactly the BM25 score, which is why the same
    vectors work both in our local index and as Pinecone `sparse_values`.

Dense
    `PineconeEmbedder` uses Pinecone's hosted inference (`multilingual-e5-large`).
    `HashingEmbedder` is an offline fallback: hashed word, bigram and
    character-trigram features projected into a fixed dimension. It is not
    semantic in the way a trained model is, but it captures morphology
    ("timeouts" ~ "timeout") and keeps the full pipeline runnable without keys.
"""
from __future__ import annotations

import asyncio
import math
import re
import zlib
from collections import Counter

import numpy as np

_TOKEN_RE = re.compile(r"[a-z0-9]+")
STOPWORDS = frozenset(
    "a an the and or of to in on for with by is are was were be been it this that these those as at from "
    "what which who whom how why when where do does did can could should would will about into over under "
    "all any each our we you your i me my they their them there here not no".split()
)
SPARSE_DIM = 2**31 - 1


def tokenize(text: str) -> list[str]:
    tokens = _TOKEN_RE.findall(text.lower())
    return [_stem(t) for t in tokens if t not in STOPWORDS and len(t) > 1]


def _stem(token: str) -> str:
    """Tiny suffix stripper; good enough to match plural/verb forms in a POC."""
    for suffix in ("ing", "ies", "es", "ed", "s"):
        if len(token) > len(suffix) + 2 and token.endswith(suffix):
            return token[: -len(suffix)] + ("y" if suffix == "ies" else "")
    return token


def _hash(term: str, mod: int) -> int:
    return zlib.crc32(term.encode()) % mod


class BM25Encoder:
    def __init__(self, k1: float = 1.2, b: float = 0.75):
        self.k1, self.b = k1, b
        self.doc_freq: Counter[str] = Counter()
        self.n_docs = 0
        self.avg_len = 1.0

    def fit(self, texts: list[str]) -> "BM25Encoder":
        lengths = []
        for text in texts:
            tokens = tokenize(text)
            lengths.append(len(tokens))
            self.doc_freq.update(set(tokens))
        self.n_docs = len(texts)
        self.avg_len = (sum(lengths) / len(lengths)) if lengths else 1.0
        return self

    def idf(self, term: str) -> float:
        df = self.doc_freq.get(term, 0)
        return math.log(1 + (self.n_docs - df + 0.5) / (df + 0.5))

    def encode_document(self, text: str) -> dict[int, float]:
        tokens = tokenize(text)
        tf = Counter(tokens)
        norm = self.k1 * (1 - self.b + self.b * len(tokens) / self.avg_len)
        return {_hash(t, SPARSE_DIM): (f * (self.k1 + 1)) / (f + norm) for t, f in tf.items()}

    def encode_query(self, text: str, *, normalize: bool = False) -> dict[int, float]:
        """IDF-weighted query vector. With `normalize`, weights are scaled so the best possible
        document score is 1.0 (a document's BM25 term weight never exceeds k1 + 1)."""
        weights: dict[int, float] = {}
        for term in set(tokenize(text)):
            weights[_hash(term, SPARSE_DIM)] = self.idf(term)
        if normalize and weights:
            ceiling = sum(weights.values()) * (self.k1 + 1)
            weights = {k: v / ceiling for k, v in weights.items()}
        return weights

    def to_state(self) -> dict:
        return {"doc_freq": dict(self.doc_freq), "n_docs": self.n_docs, "avg_len": self.avg_len}


class HashingEmbedder:
    name = "local-hashing"

    def __init__(self, dim: int = 384):
        self.dim = dim

    def _embed_one(self, text: str) -> np.ndarray:
        vec = np.zeros(self.dim, dtype=np.float32)
        tokens = tokenize(text)
        features = tokens + [f"{a}_{b}" for a, b in zip(tokens, tokens[1:])]
        features += [t[i : i + 3] for t in tokens if len(t) > 4 for i in range(len(t) - 2)]
        for feature in features:
            h = zlib.crc32(feature.encode())
            vec[h % self.dim] += 1.0 if (h >> 16) & 1 else -1.0
        norm = np.linalg.norm(vec)
        return vec / norm if norm else vec

    async def embed(self, texts: list[str], *, is_query: bool = False) -> list[np.ndarray]:
        return [self._embed_one(t) for t in texts]


class PineconeEmbedder:
    def __init__(self, pc, model: str):
        self.pc = pc
        self.name = model

    async def embed(self, texts: list[str], *, is_query: bool = False) -> list[np.ndarray]:
        def _call():
            out = []
            for start in range(0, len(texts), 90):  # inference API batch limit
                result = self.pc.inference.embed(
                    model=self.name,
                    inputs=texts[start : start + 90],
                    parameters={"input_type": "query" if is_query else "passage", "truncate": "END"},
                )
                out.extend(np.array(item["values"], dtype=np.float32) for item in result)
            return out

        # The Pinecone SDK is synchronous; run it off the event loop.
        return await asyncio.to_thread(_call)

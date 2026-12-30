"""Conversational memory.

Design (also discussed in docs/ARCHITECTURE.md#memory):

Short-term / session memory  (`SessionMemory`)
    * The last `memory_window_turns` turns are kept verbatim - recent context
      is where follow-ups ("what about the second one?") get resolved.
    * Older turns are folded into a rolling summary so the prompt stays
      bounded no matter how long the session runs.
    * `recent_sources` keeps the document ids cited in recent turns, so a
      follow-up can be answered against the same documents.
    Stored in-process keyed by session id. The interface is small on purpose so
    it can move to Redis without touching the agents.

Long-term memory  (`LongTermMemory`)
    * Per-user facts and preferences ("I work in the payments team",
      "keep answers short") extracted from explicit statements.
    * An archive of past Q/A pairs across sessions; at the start of a turn the
      most similar past interactions (BM25 over the questions) are recalled.
    Persisted as JSON on disk.

Memory is *read* by the supervisor (to rewrite the question) and the response
agent (for continuity), and *written* only by the final `update_memory` node,
after validation - so a blocked or failed answer never pollutes memory.
"""
from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from app.config import get_settings
from app.retrieval.encoders import BM25Encoder, tokenize


@dataclass
class Turn:
    question: str
    answer: str
    sources: list[str] = field(default_factory=list)
    ts: float = field(default_factory=time.time)


@dataclass
class SessionMemory:
    session_id: str
    user_id: str
    turns: list[Turn] = field(default_factory=list)
    summary: str = ""

    def recent(self) -> list[Turn]:
        return self.turns[-get_settings().memory_window_turns :]

    @property
    def recent_sources(self) -> list[str]:
        seen: list[str] = []
        for turn in reversed(self.recent()):
            for src in turn.sources:
                if src not in seen:
                    seen.append(src)
        return seen[:10]

    def add_turn(self, turn: Turn) -> dict:
        """Append a turn; fold the overflow into the rolling summary. Returns a description of the update."""
        self.turns.append(turn)
        window = get_settings().memory_window_turns
        folded = 0
        while len(self.turns) > window:
            old = self.turns.pop(0)
            self.summary = _fold_summary(self.summary, old)
            folded += 1
        return {"turns_in_window": len(self.turns), "folded_into_summary": folded}

    def as_prompt_context(self) -> str:
        parts = []
        if self.summary:
            parts.append(f"Earlier in this conversation (summary): {self.summary}")
        for t in self.recent():
            parts.append(f"User: {t.question}\nAssistant: {_shorten(t.answer, 600)}")
        return "\n\n".join(parts)


def _shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + " ..."


def _fold_summary(summary: str, turn: Turn) -> str:
    """Extractive summary: keep the question and the answer's first sentence.

    Deterministic on purpose: summarisation runs on every turn and should not
    add LLM latency or a failure mode. Bounded to ~1500 characters.
    """
    first_sentence = re.split(r"(?<=[.!?])\s", turn.answer.strip(), maxsplit=1)[0]
    entry = f"Q: {turn.question} -> {_shorten(first_sentence, 200)}"
    combined = f"{summary} | {entry}" if summary else entry
    return combined[-1500:]


class SessionStore:
    def __init__(self) -> None:
        self._sessions: dict[str, SessionMemory] = {}
        self._lock = threading.Lock()

    def get(self, session_id: str, user_id: str) -> SessionMemory:
        with self._lock:
            mem = self._sessions.get(session_id)
            if mem is None or mem.user_id != user_id:  # sessions are never shared across users
                mem = SessionMemory(session_id, user_id)
                self._sessions[session_id] = mem
            return mem

    def clear(self, session_id: str) -> None:
        with self._lock:
            self._sessions.pop(session_id, None)


# --- long-term ------------------------------------------------------------------

_FACT_PATTERNS = [
    re.compile(r"\bremember (?:that )?(.+)", re.I),
    re.compile(r"\b(i (?:work|am working) (?:in|on|for) .+)", re.I),
    re.compile(r"\b(i(?:'m| am) (?:the |a |an )?[a-z ]{3,40}(?:engineer|manager|lead|analyst|owner|officer))", re.I),
    re.compile(r"\b((?:please )?(?:always|keep) (?:answers?|responses?) .+)", re.I),
    re.compile(r"\b(i prefer .+)", re.I),
]


class LongTermMemory:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or get_settings().long_term_memory_path
        self._lock = threading.Lock()
        self._data: dict[str, dict] = self._load()

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def _user(self, user_id: str) -> dict:
        return self._data.setdefault(user_id, {"facts": [], "interactions": []})

    def facts(self, user_id: str) -> list[str]:
        return list(self._user(user_id)["facts"])

    @staticmethod
    def extract_facts(question: str) -> list[str]:
        facts = []
        for pattern in _FACT_PATTERNS:
            match = pattern.search(question)
            if match:
                facts.append(match.group(1).strip().rstrip(".?!")[:200])
        return facts

    def recall(self, user_id: str, question: str, k: int = 2, exclude_session_id: str | None = None) -> list[dict]:
        """Most relevant past interactions of this user from *other* sessions.

        The current session is already covered by the session window, so it is
        excluded here. Repeated questions are collapsed to their most recent
        occurrence so the k slots hold distinct interactions.
        """
        past = [p for p in self._user(user_id)["interactions"] if p["session_id"] != exclude_session_id]
        if not past or not tokenize(question):
            return []
        latest: dict[str, dict] = {}
        for p in past:  # chronological, so later entries overwrite earlier ones
            latest[" ".join(tokenize(p["question"]))] = p
        candidates = list(latest.values())
        bm25 = BM25Encoder().fit([p["question"] for p in candidates])
        q = bm25.encode_query(question)
        scored = []
        for p in candidates:
            d = bm25.encode_document(p["question"])
            score = sum(w * d.get(t, 0.0) for t, w in q.items())
            if score > 1.0:
                scored.append((score, p))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [p for _, p in scored[:k]]

    def remember(self, user_id: str, session_id: str, question: str, answer: str, sources: list[str]) -> dict:
        with self._lock:
            user = self._user(user_id)
            new_facts = [f for f in self.extract_facts(question) if f not in user["facts"]]
            user["facts"].extend(new_facts)
            user["facts"] = user["facts"][-20:]
            user["interactions"].append(
                {"session_id": session_id, "question": question, "answer": _shorten(answer, 400), "sources": sources, "ts": time.time()}
            )
            user["interactions"] = user["interactions"][-200:]
            self._save()
        return {"new_facts": new_facts, "archived_interactions": len(user["interactions"])}


session_store = SessionStore()
_long_term: LongTermMemory | None = None


def get_long_term_memory() -> LongTermMemory:
    global _long_term
    if _long_term is None:
        _long_term = LongTermMemory()
    return _long_term


__all__ = ["Turn", "SessionMemory", "session_store", "get_long_term_memory", "LongTermMemory", "asdict"]

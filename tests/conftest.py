import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Tests run fully offline and deterministic: no LLM, no Pinecone, no LangSmith.
os.environ["ANTHROPIC_API_KEY"] = ""
os.environ["PINECONE_API_KEY"] = ""
os.environ["LANGSMITH_TRACING"] = "false"
os.environ["LOG_LEVEL"] = "WARNING"


@pytest.fixture(autouse=True)
def isolated_runtime(tmp_path, monkeypatch):
    """Each test gets its own memory / audit / feedback files and a fresh settings object."""
    from app import config

    monkeypatch.setenv("LONG_TERM_MEMORY_PATH", str(tmp_path / "ltm.json"))
    monkeypatch.setenv("AUDIT_LOG_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("FEEDBACK_PATH", str(tmp_path / "feedback.jsonl"))
    config.get_settings.cache_clear()

    import app.memory.store as store
    import app.llm.client as llm
    from app.resilience import BREAKERS

    store._long_term = None
    store.session_store._sessions.clear()
    llm._gateway = None
    for breaker in BREAKERS.values():
        breaker.record_success()
    yield
    config.get_settings.cache_clear()


@pytest.fixture
async def kb():
    from app.retrieval.knowledge_base import get_knowledge_base

    knowledge_base = get_knowledge_base()
    if not knowledge_base.chunks:
        await knowledge_base.build()
    return knowledge_base

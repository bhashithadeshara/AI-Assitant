"""Central configuration.

Every tunable lives here and is read from environment variables (or a `.env`
file). Nothing else in the code base reads `os.environ` directly, which keeps
behaviour explainable: if you want to know why the system did something, the
answer is either in the code or in this one object.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT_DIR / ".env", extra="ignore")

    # --- Branding -----------------------------------------------------------
    brand_name: str = "Northwind Commercial Bank"
    assistant_name: str = "Atlas"

    # --- LLM ----------------------------------------------------------------
    anthropic_api_key: str | None = None
    llm_model: str = "claude-opus-5-5"          # answer generation, research synthesis
    llm_fast_model: str = "claude-opus-5-5"     # routing / batch analysis (set to a cheaper model to cut cost)
    llm_effort_fast: str = "low"
    llm_effort_answer: str = "medium"
    llm_timeout_s: float = 60.0
    llm_max_retries: int = 2
    llm_server_fallback: bool = True            # server-side refusal fallbacks

    # --- Retrieval ----------------------------------------------------------
    pinecone_api_key: str | None = None
    pinecone_index: str = "enterprise-kb"
    pinecone_cloud: str = "aws"
    pinecone_region: str = "us-east-1"
    pinecone_embed_model: str = "multilingual-e5-large"
    pinecone_rerank_model: str = "bge-reranker-v2-m3"
    hybrid_alpha: float = Field(0.6, ge=0.0, le=1.0)  # weight of dense score vs sparse
    retrieval_top_k: int = 8
    retrieval_candidates: int = 25                    # pre-rerank candidate pool
    local_embed_dim: int = 384

    # --- Research agent (RLM) ----------------------------------------------
    rlm_batch_size: int = 3
    rlm_max_depth: int = 2
    rlm_max_chars_per_call: int = 2500   # text budget per sub-agent call; bigger batches are split recursively
    rlm_max_docs: int = 40

    # --- Security -----------------------------------------------------------
    auth_secret: str = "change-me-in-production"
    token_ttl_s: int = 8 * 3600
    max_question_chars: int = 2000
    # Token bucket: capacity / refill-per-second, per role
    rate_viewer: str = "10/0.2"
    rate_analyst: str = "20/0.5"
    rate_admin: str = "50/1.0"

    # --- Tools / MCP --------------------------------------------------------
    tool_timeout_s: float = 15.0
    mcp_timeout_s: float = 20.0
    analysis_timeout_s: float = 5.0

    # --- Memory -------------------------------------------------------------
    memory_window_turns: int = 6
    long_term_memory_path: Path = ROOT_DIR / "data" / "runtime" / "long_term_memory.json"
    feedback_path: Path = ROOT_DIR / "data" / "runtime" / "feedback.jsonl"
    audit_log_path: Path = ROOT_DIR / "data" / "runtime" / "audit.jsonl"

    # --- Data ---------------------------------------------------------------
    docs_dir: Path = ROOT_DIR / "data" / "docs"
    enterprise_data_path: Path = ROOT_DIR / "data" / "enterprise.json"

    # --- Observability ------------------------------------------------------
    langsmith_tracing: bool = False
    langsmith_api_key: str | None = None
    langsmith_project: str = "enterprise-assistant"
    log_level: str = "INFO"

    # --- Demo: fault injection ---------------------------------------------
    # Comma separated: llm,vector,mcp,tool_timeout. Used to demonstrate graceful degradation.
    fault_inject: str = ""

    def fault(self, name: str) -> bool:
        return name in {f.strip() for f in self.fault_inject.split(",") if f.strip()}

    def rate_for(self, role: str) -> tuple[float, float]:
        raw = getattr(self, f"rate_{role}", self.rate_viewer)
        capacity, refill = raw.split("/")
        return float(capacity), float(refill)

    @property
    def llm_enabled(self) -> bool:
        return bool(self.anthropic_api_key)


@lru_cache
def get_settings() -> Settings:
    return Settings()

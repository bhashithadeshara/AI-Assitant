"""Agent activity events and LangSmith helpers.

`emit()` pushes a structured event onto LangGraph's custom stream. The API
forwards these events to the UI as Server-Sent Events, which is how the
Agent Activity panel shows node transitions, tool calls, retrieval status,
memory updates and validation results in real time.

The same information is captured in LangSmith: LangGraph traces every node,
`traceable` decorates retrieval/tool functions, and the Anthropic client is
wrapped so each LLM call is a child run.
"""
from __future__ import annotations

import os
import time
from typing import Any

from app.config import get_settings
from app.logging_setup import get_logger

log = get_logger("agent.events")


def configure_langsmith() -> None:
    """Export LangSmith env vars so LangGraph / langsmith pick them up."""
    s = get_settings()
    if s.langsmith_tracing:
        # Values may come from .env (read by pydantic-settings) rather than the process
        # environment, so export them for the langsmith client.
        os.environ["LANGSMITH_TRACING"] = "true"
        os.environ.setdefault("LANGSMITH_PROJECT", s.langsmith_project)
        if s.langsmith_api_key:
            os.environ.setdefault("LANGSMITH_API_KEY", s.langsmith_api_key)


def emit(event_type: str, **data: Any) -> None:
    event = {"type": event_type, "ts": round(time.time(), 3), **data}
    log.info("agent_event", **{k: v for k, v in event.items() if k not in ("text", "delta")})
    try:
        from langgraph.config import get_stream_writer

        get_stream_writer()(event)
    except Exception:
        # Called outside a graph run (e.g. unit tests, ingestion script) - logging is enough.
        pass


try:
    from langsmith import traceable
except ImportError:  # pragma: no cover
    def traceable(*_args, **_kwargs):
        def deco(fn):
            return fn
        return deco

__all__ = ["emit", "traceable", "configure_langsmith"]

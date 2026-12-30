"""LLM gateway.

All model calls go through `LLMGateway`, which gives the rest of the system
one place for: model selection, timeouts/retries, circuit breaking, LangSmith
tracing, refusal handling and JSON parsing.

Model choice (see docs/ARCHITECTURE.md#model-selection): Claude Opus 5.5 is
used for every role. Routing and per-batch analysis run at `effort=low` so
they are fast and cheap; answer synthesis runs at `medium`. A cheaper model can
be configured for the fast path via `LLM_FAST_MODEL` without code changes.

If no API key is configured, or the LLM is failing, callers receive
`LLMError` and fall back to deterministic logic (keyword routing, extractive
answers). That keeps the platform usable - and testable - offline.
"""
from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from typing import Any

import anthropic

from app.config import get_settings
from app.errors import CircuitOpenError, LLMError
from app.logging_setup import get_logger
from app.resilience import BREAKERS

log = get_logger(__name__)

_FALLBACK_BETA = "server-side-fallback-2026-07-01"


def _build_client() -> anthropic.AsyncAnthropic | None:
    settings = get_settings()
    if not settings.llm_enabled:
        return None
    client = anthropic.AsyncAnthropic(
        api_key=settings.anthropic_api_key,
        timeout=settings.llm_timeout_s,
        max_retries=settings.llm_max_retries,
    )
    if settings.langsmith_tracing:
        # Every messages.create / stream call becomes an "llm" run in LangSmith,
        # nested under the active LangGraph node.
        from langsmith.wrappers import wrap_anthropic

        client = wrap_anthropic(client)
    return client


class LLMGateway:
    def __init__(self) -> None:
        self.settings = get_settings()
        self._client = _build_client()
        self._breaker = BREAKERS["llm"]

    @property
    def available(self) -> bool:
        return self._client is not None and self._breaker.state != "open" and not self.settings.fault("llm")

    def _request(self, *, fast: bool, system: str, messages: list[dict], max_tokens: int) -> dict[str, Any]:
        s = self.settings
        request: dict[str, Any] = {
            "model": s.llm_fast_model if fast else s.llm_model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": messages,
            "output_config": {"effort": s.llm_effort_fast if fast else s.llm_effort_answer},
        }
        if s.llm_server_fallback:
            # If a safety classifier declines, the API retries on a fallback model server-side.
            request["betas"] = [_FALLBACK_BETA]
            request["extra_body"] = {"fallbacks": "default"}
        return request

    def _check_ready(self) -> None:
        if self.settings.fault("llm"):
            raise LLMError("LLM failure injected (FAULT_INJECT=llm).")
        if self._client is None:
            raise LLMError("No ANTHROPIC_API_KEY configured; using deterministic fallback.")

    async def complete(self, system: str, user: str, *, fast: bool = True, max_tokens: int = 4000) -> str:
        self._check_ready()
        request = self._request(fast=fast, system=system, messages=[{"role": "user", "content": user}], max_tokens=max_tokens)
        try:
            response = await self._breaker.call(self._client.beta.messages.create(**request))
        except CircuitOpenError as exc:
            raise LLMError(str(exc)) from exc
        except anthropic.APIStatusError as exc:
            log.warning("llm_status_error", status=exc.status_code, message=exc.message)
            raise LLMError(f"LLM returned HTTP {exc.status_code}.") from exc
        except anthropic.APIConnectionError as exc:  # includes timeouts
            raise LLMError("Could not reach the LLM.") from exc

        if response.stop_reason == "refusal":
            raise LLMError("The model declined this request.", detail={"stop_reason": "refusal"})
        return "".join(b.text for b in response.content if b.type == "text").strip()

    async def complete_json(self, system: str, user: str, *, fast: bool = True, max_tokens: int = 4000) -> Any:
        text = await self.complete(system + "\n\nRespond with a single JSON value and nothing else.", user, fast=fast, max_tokens=max_tokens)
        return parse_json(text)

    async def stream(self, system: str, messages: list[dict], *, max_tokens: int = 8000) -> AsyncIterator[str]:
        """Yield answer text deltas as the model produces them."""
        self._check_ready()
        try:
            self._breaker.before_call()
        except CircuitOpenError as exc:
            raise LLMError(str(exc)) from exc

        request = self._request(fast=False, system=system, messages=messages, max_tokens=max_tokens)
        try:
            async with self._client.beta.messages.stream(**request) as stream:
                async for text in stream.text_stream:
                    yield text
                final = await stream.get_final_message()
        except anthropic.APIStatusError as exc:
            self._breaker.record_failure()
            raise LLMError(f"LLM returned HTTP {exc.status_code}.") from exc
        except anthropic.APIConnectionError as exc:
            self._breaker.record_failure()
            raise LLMError("Could not reach the LLM.") from exc
        self._breaker.record_success()
        if final.stop_reason == "refusal":
            raise LLMError("The model declined this request.", detail={"stop_reason": "refusal"})


def parse_json(text: str) -> Any:
    """Parse JSON from a model reply, tolerating ```json fences or leading prose."""
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"(\{.*\}|\[.*\])", cleaned, flags=re.DOTALL)
        if match:
            try:
                return json.loads(match.group(1))
            except json.JSONDecodeError:
                pass
    raise LLMError("LLM returned invalid JSON.", detail={"raw": text[:300]})


_gateway: LLMGateway | None = None


def get_llm() -> LLMGateway:
    global _gateway
    if _gateway is None:
        _gateway = LLMGateway()
    return _gateway

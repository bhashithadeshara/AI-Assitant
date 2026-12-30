"""Resilience primitives shared by every external dependency.

* `CircuitBreaker` - after N consecutive failures a dependency is considered
  down for `reset_after_s`; calls fail fast with `CircuitOpenError` instead
  of every request paying the full timeout. This stops one failing service
  from cascading into slow responses everywhere (the "butterfly effect").
* `with_timeout` - wraps a coroutine with `asyncio.wait_for` and converts the
  timeout into a typed `ToolTimeoutError`.
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable
from typing import TypeVar

from app.errors import CircuitOpenError, ToolTimeoutError
from app.logging_setup import get_logger

T = TypeVar("T")
log = get_logger(__name__)


class CircuitBreaker:
    def __init__(self, name: str, failure_threshold: int = 3, reset_after_s: float = 30.0):
        self.name = name
        self.failure_threshold = failure_threshold
        self.reset_after_s = reset_after_s
        self._failures = 0
        self._opened_at: float | None = None

    @property
    def state(self) -> str:
        if self._opened_at is None:
            return "closed"
        if time.monotonic() - self._opened_at >= self.reset_after_s:
            return "half_open"
        return "open"

    def before_call(self) -> None:
        if self.state == "open":
            raise CircuitOpenError(f"{self.name} circuit is open; failing fast.")

    def record_success(self) -> None:
        self._failures = 0
        self._opened_at = None

    def record_failure(self) -> None:
        self._failures += 1
        if self._failures >= self.failure_threshold:
            if self._opened_at is None:
                log.warning("circuit_opened", dependency=self.name, failures=self._failures)
            self._opened_at = time.monotonic()

    async def call(self, coro: Awaitable[T]) -> T:
        try:
            self.before_call()
        except CircuitOpenError:
            if asyncio.iscoroutine(coro):
                coro.close()  # avoid "coroutine was never awaited" warnings
            raise
        try:
            result = await coro
        except Exception:
            self.record_failure()
            raise
        self.record_success()
        return result


async def with_timeout(coro: Awaitable[T], timeout_s: float, what: str) -> T:
    try:
        return await asyncio.wait_for(coro, timeout=timeout_s)
    except asyncio.TimeoutError as exc:
        raise ToolTimeoutError(f"{what} timed out after {timeout_s:.0f}s.") from exc


BREAKERS = {
    "llm": CircuitBreaker("llm"),
    "vector": CircuitBreaker("vector"),
    "mcp": CircuitBreaker("mcp"),
}

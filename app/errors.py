"""Typed exception hierarchy.

Each external dependency gets its own error type so that agents can decide
how to degrade (e.g. a vector DB failure falls back to the local index, an
LLM failure falls back to extractive answering) instead of catching `Exception`.
"""
from __future__ import annotations


class AppError(Exception):
    code = "internal_error"
    http_status = 500

    def __init__(self, message: str, *, detail: dict | None = None):
        super().__init__(message)
        self.message = message
        self.detail = detail or {}


class InvalidRequestError(AppError):
    code = "invalid_request"
    http_status = 400


class AuthenticationError(AppError):
    code = "unauthenticated"
    http_status = 401


class AuthorizationError(AppError):
    code = "forbidden"
    http_status = 403


class RateLimitExceeded(AppError):
    code = "rate_limited"
    http_status = 429

    def __init__(self, message: str, retry_after_s: float):
        super().__init__(message, detail={"retry_after_s": round(retry_after_s, 2)})
        self.retry_after_s = retry_after_s


class GuardrailViolation(AppError):
    code = "guardrail_violation"
    http_status = 400


class DependencyError(AppError):
    """Base for failures of something outside our process."""
    code = "dependency_error"
    http_status = 503


class LLMError(DependencyError):
    code = "llm_unavailable"


class VectorStoreError(DependencyError):
    code = "vector_store_unavailable"


class MCPError(DependencyError):
    code = "mcp_unavailable"


class ToolError(AppError):
    code = "tool_error"
    http_status = 500


class ToolTimeoutError(ToolError):
    code = "tool_timeout"
    http_status = 504


class CircuitOpenError(DependencyError):
    code = "circuit_open"

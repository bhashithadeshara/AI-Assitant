"""MCP client: calls the enterprise-data MCP server over stdio.

A fresh stdio session per call keeps the client stateless and makes failure
isolation simple (a crashed server only fails the current call). The cost is
~0.5-1s process start-up, acceptable for a POC; production would keep a pooled
session or use the streamable-HTTP transport.
"""
from __future__ import annotations

import json
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from app.config import ROOT_DIR, get_settings
from app.errors import MCPError, ToolTimeoutError
from app.resilience import BREAKERS, with_timeout


def _server_params() -> StdioServerParameters:
    return StdioServerParameters(command=sys.executable, args=["-m", "mcp_server.server"], cwd=str(ROOT_DIR))


async def _call(tool: str, arguments: dict):
    async with stdio_client(_server_params()) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool(tool, arguments)
    if getattr(result, "isError", False) or getattr(result, "is_error", False):
        texts = [getattr(c, "text", "") for c in getattr(result, "content", [])]
        raise MCPError(f"MCP tool '{tool}' returned an error: {' '.join(texts)[:300]}")
    structured = getattr(result, "structuredContent", None) or getattr(result, "structured_content", None)
    if structured is not None:
        # FastMCP-style servers wrap list results as {"result": [...]}
        return structured.get("result", structured) if isinstance(structured, dict) else structured
    texts = [getattr(c, "text", "") for c in getattr(result, "content", [])]
    parsed = []
    for t in texts:
        try:
            parsed.append(json.loads(t))
        except json.JSONDecodeError:
            parsed.append(t)
    return parsed[0] if len(parsed) == 1 else parsed


async def call_mcp_tool(tool: str, arguments: dict):
    settings = get_settings()
    if settings.fault("mcp"):
        raise MCPError("MCP failure injected (FAULT_INJECT=mcp).")
    try:
        return await BREAKERS["mcp"].call(with_timeout(_call(tool, arguments), settings.mcp_timeout_s, f"MCP tool {tool}"))
    except (MCPError, ToolTimeoutError):
        raise
    except Exception as exc:
        # Normalise transport / process errors (incl. ExceptionGroups from anyio) into one type.
        raise MCPError(f"MCP call '{tool}' failed: {type(exc).__name__}: {exc}"[:400]) from exc

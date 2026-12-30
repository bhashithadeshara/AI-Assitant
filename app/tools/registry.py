"""Tool registry: the only way any agent can execute a tool.

`execute_tool()` enforces, in order:
  1. the tool exists (agents cannot invent tools),
  2. the *authenticated user's* role grants the tool's permission (RBAC),
  3. the arguments validate against the tool's Pydantic schema,
  4. tools marked `requires_approval` were approved by a human (HITL node),
  5. a timeout, plus circuit breaking for remote dependencies,
and writes an audit record for every attempt, allowed or not.

Because these checks run here - not in a prompt - a manipulated model cannot
bypass them: it can only *ask* for a tool, never authorise itself.
"""
from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, Field, ValidationError, field_validator

from app.auth.rbac import Permission, User
from app.config import get_settings
from app.errors import AppError, AuthorizationError, ToolError, ToolTimeoutError
from app.logging_setup import get_logger
from app.observability import emit, traceable
from app.resilience import with_timeout

log = get_logger(__name__)


@dataclass
class ToolContext:
    user: User
    session_id: str
    approved: bool = False
    shared: dict = field(default_factory=dict)  # e.g. evidence records for the analysis tool


@dataclass
class ToolSpec:
    name: str
    description: str
    permission: Permission
    args_model: type[BaseModel]
    handler: Callable[[BaseModel, ToolContext], Awaitable[Any]]
    requires_approval: bool = False
    timeout_s: float | None = None

    def describe(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "permission": self.permission.value,
            "requires_approval": self.requires_approval,
            "args_schema": self.args_model.model_json_schema(),
        }


@dataclass
class ToolResult:
    tool: str
    status: str  # ok | denied | invalid | error | timeout | pending_approval
    output: Any = None
    error: str | None = None
    duration_ms: int = 0
    args: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "tool": self.tool, "status": self.status, "output": self.output, "error": self.error,
            "duration_ms": self.duration_ms, "args": self.args,
        }


_REGISTRY: dict[str, ToolSpec] = {}


def register(spec: ToolSpec) -> None:
    _REGISTRY[spec.name] = spec


def get_tool(name: str) -> ToolSpec | None:
    return _REGISTRY.get(name)


def tools_for(user: User) -> list[ToolSpec]:
    """Tools the user's role may use. Only these are ever described to the LLM."""
    return [t for t in _REGISTRY.values() if user.can(t.permission)]


def _audit(record: dict) -> None:
    path = get_settings().audit_log_path
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, default=str) + "\n")


@traceable(run_type="tool", name="execute_tool")
async def execute_tool(name: str, raw_args: dict, ctx: ToolContext) -> ToolResult:
    started = time.perf_counter()
    spec = _REGISTRY.get(name)
    result: ToolResult
    emit("tool_call", tool=name, status="started", args=raw_args)

    if spec is None:
        result = ToolResult(name, "invalid", error=f"Unknown tool '{name}'.", args=raw_args)
    elif not ctx.user.can(spec.permission):
        result = ToolResult(
            name, "denied", args=raw_args,
            error=f"Role '{ctx.user.role}' lacks permission '{spec.permission}' for tool '{name}'.",
        )
    else:
        try:
            args = spec.args_model.model_validate(raw_args)
        except ValidationError as exc:
            result = ToolResult(name, "invalid", args=raw_args, error=f"Invalid arguments: {exc.errors(include_url=False)}")
        else:
            if spec.requires_approval and not ctx.approved:
                result = ToolResult(name, "pending_approval", args=args.model_dump(), error="Human approval required.")
            else:
                timeout = spec.timeout_s or get_settings().tool_timeout_s
                try:
                    if get_settings().fault("tool_timeout"):
                        await with_timeout(asyncio.sleep(timeout + 1), 0.05, f"Tool {name}")
                    output = await with_timeout(spec.handler(args, ctx), timeout, f"Tool {name}")
                    result = ToolResult(name, "ok", output=output, args=args.model_dump())
                except ToolTimeoutError as exc:
                    result = ToolResult(name, "timeout", error=exc.message, args=args.model_dump())
                except AuthorizationError as exc:
                    result = ToolResult(name, "denied", error=exc.message, args=args.model_dump())
                except AppError as exc:
                    result = ToolResult(name, "error", error=exc.message, args=args.model_dump())
                except Exception as exc:  # last-resort guard: a tool bug must not crash the graph
                    log.exception("tool_crashed", tool=name)
                    result = ToolResult(name, "error", error=f"{type(exc).__name__}: {exc}", args=args.model_dump())

    result.duration_ms = int((time.perf_counter() - started) * 1000)
    _audit({
        "ts": time.time(), "user": ctx.user.user_id, "role": ctx.user.role.value, "session": ctx.session_id,
        "tool": name, "status": result.status, "args": result.args, "error": result.error, "duration_ms": result.duration_ms,
    })
    emit("tool_call", tool=name, status=result.status, duration_ms=result.duration_ms, error=result.error,
         output_preview=_preview(result.output))
    return result


def _preview(output: Any, limit: int = 300) -> str | None:
    if output is None:
        return None
    text = json.dumps(output, default=str)
    return text if len(text) <= limit else text[:limit] + "..."


# ============================================================================
# Tool definitions
# ============================================================================

class KnowledgeSearchArgs(BaseModel):
    query: str = Field(min_length=2, max_length=500)
    document_type: str | None = Field(None, pattern=r"^[a-z_]+$")
    department: str | None = Field(None, pattern=r"^[a-z\-]+$")
    since: str | None = Field(None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="ISO date lower bound on created_date")
    until: str | None = Field(None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="ISO date upper bound on created_date")
    doc_ids: list[str] | None = Field(None, max_length=20, description="Restrict to these documents (follow-up questions)")
    top_k: int = Field(8, ge=1, le=20)


async def _knowledge_search(args: KnowledgeSearchArgs, ctx: ToolContext):
    from app.retrieval.knowledge_base import get_knowledge_base

    filters: dict = {}
    if args.document_type:
        filters["document_type"] = {"$eq": args.document_type}
    date_range = {}
    if args.since:
        date_range["$gte"] = int(args.since.replace("-", ""))
    if args.until:
        date_range["$lte"] = int(args.until.replace("-", ""))
    if date_range:
        filters["created_ts"] = date_range
    if args.doc_ids:
        filters["doc_id"] = {"$in": args.doc_ids}
    result = await get_knowledge_base().search(
        args.query, clearance=ctx.user.clearance, filters=filters,
        namespaces=[args.department] if args.department else None, top_k=args.top_k,
    )
    return result


class AnalysisArgs(BaseModel):
    code: str = Field(min_length=1, max_length=4000, description="Python using `records` (list of dicts); assign the output to `result`.")
    dataset: str = Field("evidence", pattern=r"^(evidence|incidents)$")


async def _python_analysis(args: AnalysisArgs, ctx: ToolContext):
    from app.tools.sandbox import run_analysis_subprocess

    records = ctx.shared.get(args.dataset, [])
    output = await run_analysis_subprocess(args.code, records, get_settings().analysis_timeout_s)
    return {"dataset": args.dataset, "records": len(records), "result": output}


class EmployeeArgs(BaseModel):
    query: str = Field("", max_length=100)
    department: str = Field("", max_length=50)
    on_call_only: bool = False


class ServiceArgs(BaseModel):
    name: str = Field("", max_length=100)
    department: str = Field("", max_length=50)


class IncidentListArgs(BaseModel):
    service: str = Field("", max_length=100)
    since: str = Field("", pattern=r"^(\d{4}-\d{2}-\d{2})?$")
    severity: str = Field("", pattern=r"^(SEV[1-3])?$")
    root_cause_category: str = Field("", max_length=100)


class CreateIncidentArgs(BaseModel):
    title: str = Field(min_length=5, max_length=200)
    service: str = Field(min_length=2, max_length=100)
    severity: str = Field(pattern=r"^SEV[1-3]$")

    @field_validator("title")
    @classmethod
    def no_markup(cls, v: str) -> str:
        if "<" in v or "{" in v:
            raise ValueError("title must be plain text")
        return v


def _mcp_handler(tool_name: str):
    async def handler(args: BaseModel, ctx: ToolContext):
        from app.tools.mcp_client import call_mcp_tool

        return await call_mcp_tool(tool_name, args.model_dump())

    return handler


class AuditArgs(BaseModel):
    limit: int = Field(20, ge=1, le=200)


async def _audit_log(args: AuditArgs, ctx: ToolContext):
    path = get_settings().audit_log_path
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()[-args.limit :]
    return [json.loads(line) for line in lines]


class EmptyArgs(BaseModel):
    pass


async def _reindex(args: EmptyArgs, ctx: ToolContext):
    from app.retrieval.knowledge_base import get_knowledge_base

    return await get_knowledge_base().build(push_remote=True)


class RateStatusArgs(BaseModel):
    user_id: str = Field(min_length=1, max_length=50)


async def _rate_status(args: RateStatusArgs, ctx: ToolContext):
    from app.security.rate_limit import rate_limiter

    return rate_limiter.status(args.user_id)


register(ToolSpec("knowledge_search", "Hybrid search over indexed internal documents.", Permission.SEARCH, KnowledgeSearchArgs, _knowledge_search))
register(ToolSpec("python_analysis", "Run sandboxed Python over retrieved evidence or incident records for counts, trends and aggregations.", Permission.ANALYTICS, AnalysisArgs, _python_analysis))
register(ToolSpec("mcp_employee_directory", "Find employees by name, title, department or on-call status (MCP).", Permission.MCP, EmployeeArgs, _mcp_handler("search_employees")))
register(ToolSpec("mcp_service_catalog", "Look up a service's owner, tier, dependencies and SLO (MCP).", Permission.MCP, ServiceArgs, _mcp_handler("get_service")))
register(ToolSpec("mcp_incident_records", "List structured incident records filtered by service, date, severity or root cause (MCP).", Permission.MCP, IncidentListArgs, _mcp_handler("list_incidents")))
register(ToolSpec("mcp_create_incident", "Create a new incident record (MCP, state-changing).", Permission.MCP, CreateIncidentArgs, _mcp_handler("create_incident"), requires_approval=True))
register(ToolSpec("admin_audit_log", "Show recent tool-execution audit records.", Permission.ADMIN, AuditArgs, _audit_log))
register(ToolSpec("admin_reindex", "Rebuild the knowledge index (and push to Pinecone if configured).", Permission.ADMIN, EmptyArgs, _reindex, requires_approval=True, timeout_s=300))
register(ToolSpec("admin_rate_limit_status", "Show a user's rate-limit bucket.", Permission.ADMIN, RateStatusArgs, _rate_status))


def ensure_tool_permission(user: User, name: str) -> None:
    spec = get_tool(name)
    if spec is None:
        raise ToolError(f"Unknown tool '{name}'.")
    user.require(spec.permission)

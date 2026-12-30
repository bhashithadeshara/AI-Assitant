"""FastAPI application.

Endpoints
    POST /auth/login                 -> bearer token (hard-coded demo users)
    GET  /auth/me                    -> current user, permissions, clearance
    POST /chat/stream                -> Server-Sent Events: agent activity + answer tokens + final result
    POST /chat/resume                -> SSE continuation after a human approval decision
    POST /feedback                   -> thumbs up/down on an answer (stored + sent to LangSmith)
    GET  /sessions/{id}/memory       -> inspect session memory (transparency)
    DELETE /sessions/{id}/memory     -> clear session memory
    GET  /tools                      -> tools visible to the caller's role
    GET  /health                     -> dependency status incl. circuit breakers

All errors are returned as `{"error": {"code", "message", "detail"}}` with a
meaningful HTTP status; streaming endpoints report mid-stream failures as an
`error` event so the UI can degrade instead of hanging.
"""
from __future__ import annotations

import json
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from app.agents.runner import resume_turn, run_turn
from app.auth.rbac import Permission, User, authenticate, issue_token, verify_token
from app.config import get_settings
from app.errors import AppError, AuthenticationError, RateLimitExceeded
from app.llm.client import get_llm
from app.logging_setup import bind_context, clear_context, configure_logging, get_logger
from app.memory.store import get_long_term_memory, session_store
from app.observability import configure_langsmith
from app.resilience import BREAKERS
from app.retrieval.knowledge_base import get_knowledge_base
from app.security.rate_limit import rate_limiter
from app.tools.registry import tools_for

log = get_logger("api")


@asynccontextmanager
async def lifespan(_: FastAPI):
    configure_logging()
    configure_langsmith()
    stats = await get_knowledge_base().build()
    log.info("startup_complete", **stats, llm=get_llm().available)
    yield


app = FastAPI(title="Enterprise Knowledge Assistant", version="1.0.0", lifespan=lifespan)


# --- middleware & error handling ------------------------------------------------

@app.middleware("http")
async def request_context(request: Request, call_next):
    clear_context()
    request_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
    bind_context(request_id=request_id, path=request.url.path)
    started = time.perf_counter()
    response = await call_next(request)
    response.headers["x-request-id"] = request_id
    log.info("request", method=request.method, status=response.status_code, ms=int((time.perf_counter() - started) * 1000))
    return response


@app.exception_handler(AppError)
async def app_error_handler(_: Request, exc: AppError):
    headers = {}
    if isinstance(exc, RateLimitExceeded):
        headers["Retry-After"] = str(max(1, round(exc.retry_after_s)))
    log.warning("request_failed", code=exc.code, message=exc.message)
    return JSONResponse({"error": {"code": exc.code, "message": exc.message, "detail": exc.detail}}, status_code=exc.http_status, headers=headers)


@app.exception_handler(Exception)
async def unhandled_error_handler(_: Request, exc: Exception):
    log.exception("unhandled_error")
    return JSONResponse({"error": {"code": "internal_error", "message": "Unexpected error. It has been logged."}}, status_code=500)


# --- auth dependencies ------------------------------------------------------------

async def current_user(authorization: str = Header(default="")) -> User:
    if not authorization.lower().startswith("bearer "):
        raise AuthenticationError("Missing bearer token.")
    user = verify_token(authorization.split(" ", 1)[1].strip())
    bind_context(user_id=user.user_id, role=user.role.value)
    return user


def rate_limited(cost: float = 1.0):
    async def dependency(user: User = Depends(current_user)) -> User:
        await rate_limiter.check(user.user_id, user.role.value, cost)
        return user

    return dependency


# --- schemas ------------------------------------------------------------------------

class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=50)
    password: str = Field(min_length=1, max_length=200)


class ChatRequest(BaseModel):
    question: str = Field(min_length=1, max_length=4000)
    session_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_\-]+$")


class ResumeRequest(BaseModel):
    turn_id: str = Field(pattern=r"^[0-9a-f\-]{36}$")
    session_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_\-]+$")
    approved: bool


class FeedbackRequest(BaseModel):
    turn_id: str = Field(pattern=r"^[0-9a-f\-]{36}$")
    score: int = Field(ge=0, le=1, description="1 = helpful, 0 = not helpful")
    comment: str = Field("", max_length=1000)


# --- endpoints ------------------------------------------------------------------------

@app.post("/auth/login")
async def login(body: LoginRequest):
    user = authenticate(body.username, body.password)
    return {"access_token": issue_token(user), "token_type": "bearer", "user": user.public_dict()}


@app.get("/auth/me")
async def me(user: User = Depends(current_user)):
    return user.public_dict()


def _sse(events):
    async def generator():
        try:
            async for event in events:
                yield f"data: {json.dumps(event, default=str)}\n\n"
        except AppError as exc:
            yield f"data: {json.dumps({'type': 'error', 'code': exc.code, 'message': exc.message})}\n\n"
        except Exception:
            log.exception("stream_failed")
            yield f"data: {json.dumps({'type': 'error', 'code': 'internal_error', 'message': 'The assistant hit an unexpected error.'})}\n\n"
        yield "data: {\"type\": \"done\"}\n\n"

    return StreamingResponse(generator(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/chat/stream")
async def chat_stream(body: ChatRequest, user: User = Depends(rate_limited())):
    user.require(Permission.CHAT)
    bind_context(session_id=body.session_id)
    return _sse(run_turn(body.question, user, body.session_id))


@app.post("/chat/resume")
async def chat_resume(body: ResumeRequest, user: User = Depends(rate_limited())):
    user.require(Permission.CHAT)
    return _sse(resume_turn(body.turn_id, body.approved, user, body.session_id))


@app.post("/feedback")
async def feedback(body: FeedbackRequest, user: User = Depends(current_user)):
    s = get_settings()
    record = {"ts": time.time(), "user": user.user_id, **body.model_dump()}
    s.feedback_path.parent.mkdir(parents=True, exist_ok=True)
    with s.feedback_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")
    sent = False
    if s.langsmith_tracing:
        try:
            from langsmith import Client

            Client().create_feedback(run_id=body.turn_id, key="user_helpfulness", score=body.score, comment=body.comment)
            sent = True
        except Exception as exc:  # feedback must never break the UI
            log.warning("langsmith_feedback_failed", error=str(exc))
    return {"stored": True, "sent_to_langsmith": sent}


@app.get("/sessions/{session_id}/memory")
async def get_memory(session_id: str, user: User = Depends(current_user)):
    session = session_store.get(session_id, user.user_id)
    return {
        "session_id": session_id,
        "summary": session.summary,
        "turns": [{"question": t.question, "answer": t.answer[:300], "sources": t.sources} for t in session.turns],
        "recent_sources": session.recent_sources,
        "long_term_facts": get_long_term_memory().facts(user.user_id),
    }


@app.delete("/sessions/{session_id}/memory")
async def clear_memory(session_id: str, user: User = Depends(current_user)):
    session_store.get(session_id, user.user_id)  # ownership check: creates/returns only the caller's session
    session_store.clear(session_id)
    return {"cleared": True}


@app.get("/tools")
async def list_tools(user: User = Depends(current_user)):
    return [t.describe() for t in tools_for(user)]


@app.get("/health")
async def health():
    kb = get_knowledge_base()
    s = get_settings()
    return {
        "status": "ok",
        "llm": {"configured": s.llm_enabled, "available": get_llm().available, "model": s.llm_model},
        "vector_store": {"backend": "pinecone" if kb.remote else "local", "chunks": len(kb.chunks)},
        "circuit_breakers": {name: b.state for name, b in BREAKERS.items()},
        "langsmith_tracing": s.langsmith_tracing,
        "fault_injection": s.fault_inject or None,
    }

"""FastAPI backend for SubTrap Auditor.

* The LangGraph is compiled ONCE in the lifespan hook with an ``AsyncSqliteSaver``.
* The Gemini key / model never enter graph state or checkpoints: ``RoutedLLM`` reads them from a
  request-scoped ``ContextVar`` and builds a ``ResilientGeminiClient`` (capped retries, backoff,
  model fallback, explicit timeouts - see ``backend/llm.py``).
* Model / fallback metadata is tracked per request in ``LLMUsage`` and surfaced via SSE events and
  an in-memory per-thread store; it is never written to the checkpoint.
* ``/api/audit/stream`` always ends with a terminal ``status`` or ``error`` event.

Run from the project root (Python 3.11+):  ``uvicorn backend.main:app --reload --port 8000``
"""
import asyncio
import json
import logging
import os
import time
import uuid
from collections import OrderedDict
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Optional, Type, TypeVar

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Path, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.errors import GraphRecursionError
from langgraph.types import Command
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

from src.graph import AVAILABLE_MODELS, DEFAULT_MODEL, LLMClient, LLMError, build_graph, make_config
from src.parser import detect_html
from src.samples import SAMPLES
from src.state import ACTION_TYPES, MAX_RETRIES

from .llm import (
    GeminiAuthError,
    GeminiError,
    LLMUsage,
    ResilientGeminiClient,
    input_notices,
    llm_runtime_from_env,
    llm_usage_var,
    merge_summaries,
)
from .schemas import (
    ApproveRequest,
    ApproveResponse,
    AuditRequest,
    AuditSnapshot,
    ConfigOut,
    SampleOut,
)

load_dotenv()
logger = logging.getLogger("subtrap.api")
T = TypeVar("T", bound=BaseModel)

THREAD_ID_PATTERN = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
SSE_PING_SECONDS = 10
USAGE_STORE_SIZE = 256
NODE_ENGINE = {
    "ingest_parser": "deterministic",
    "audit_planner": "gemini",
    "clause_investigator": "gemini",
    "quote_verifier": "deterministic",
    "citation_repair": "gemini",
    "risk_scorer": "deterministic",
    "human_approval_gate": "human",
    "action_drafter": "gemini",
}


# --------------------------------------------------------------------------- #
# Request-scoped LLM credentials (kept out of graph state / checkpoints)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class LLMSettings:
    api_key: str
    model: str


_llm_settings: ContextVar[Optional[LLMSettings]] = ContextVar("subtrap_llm_settings", default=None)


def _env_key() -> str:
    return os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or ""


def resolve_settings(header_key: Optional[str], model: Optional[str]) -> LLMSettings:
    """Per-request key (header) wins over the server's env key."""
    return LLMSettings(
        api_key=(header_key or "").strip() or _env_key(),
        model=model or os.getenv("GEMINI_MODEL", DEFAULT_MODEL),
    )


def new_usage(settings: LLMSettings) -> LLMUsage:
    """Fresh per-request usage tracker (primary + configured fallback model)."""
    fallback = llm_runtime_from_env().fallback_model
    return LLMUsage(settings.model, fallback if fallback != settings.model else None)


class RoutedLLM:
    """``LLMClient`` that builds a ``ResilientGeminiClient`` from the current request's settings.

    Transient 503 / 504 / 429 / timeout errors are retried (max 2 retries, ~1s then ~2s backoff),
    then the fallback model gets the same treatment; auth / bad-request errors fail fast.
    No sampling parameters are sent to Gemini.
    """

    def __init__(
        self,
        chat_factory: Optional[Callable[[str, float], Any]] = None,
        sleep: Optional[Callable[[float], None]] = None,
    ) -> None:
        self._chat_factory = chat_factory
        self._sleep = sleep

    def structured(self, schema: Type[T], system: str, user: str) -> T:
        settings = _llm_settings.get() or resolve_settings(None, None)
        if not settings.api_key:
            raise GeminiAuthError("No Gemini API key supplied (X-Gemini-Api-Key header or GEMINI_API_KEY env var).")
        rt = llm_runtime_from_env()
        extra: dict[str, Any] = {}
        if self._sleep is not None:
            extra["sleep"] = self._sleep
        client = ResilientGeminiClient(
            settings.api_key,
            settings.model,
            fallback_model=rt.fallback_model,
            timeout=rt.timeout,
            max_retries=rt.max_retries,
            budget_seconds=rt.budget_seconds,
            doc_budget_chars=rt.doc_budget_chars,
            usage=llm_usage_var.get(),
            chat_factory=self._chat_factory,
            **extra,
        )
        return client.structured(schema, system, user)


# --------------------------------------------------------------------------- #
# Snapshot / event helpers
# --------------------------------------------------------------------------- #

_SNAPSHOT_KEYS = (
    "is_html", "error", "retry_count", "friction_score", "risk_grade", "severity_breakdown",
    "category_breakdown", "audit_plan", "dom_signals", "verified_findings", "rejected_findings",
    "rejection_log", "repaired_findings", "dropped_findings", "approval", "drafted_notice", "trace",
)


async def load_snapshot(graph: Any, thread_id: str) -> Optional[dict[str, Any]]:
    """Read a thread's checkpointed state via ``aget_state``; ``None`` if unknown."""
    snap = await graph.aget_state(make_config(thread_id))
    values = dict(snap.values or {})
    if not values:
        return None
    pending: Optional[dict[str, Any]] = None
    for task in snap.tasks:
        for itr in getattr(task, "interrupts", ()) or ():
            pending = itr.value
            break
        if pending is not None:
            break
    if values.get("error"):
        status = "error"
    elif pending is not None:
        status = "paused_for_approval"
    elif snap.next:
        status = "running"  # in flight, or stranded after a failed/cancelled step
    else:
        status = "completed"
    data = {k: values[k] for k in _SNAPSHOT_KEYS if values.get(k) is not None}
    data.update(thread_id=thread_id, status=status, pending_approval=pending, next_nodes=list(snap.next or ()))
    return AuditSnapshot(**data).model_dump()


def node_event(node: str, update: Optional[dict[str, Any]], calls: Optional[list[dict[str, Any]]] = None) -> dict[str, Any]:
    """Convert a LangGraph ``updates`` chunk into a compact SSE payload.

    ``calls`` are the Gemini calls made by this node (from ``LLMUsage``), adding
    ``model_used`` / ``fallback_used`` / ``retries`` without touching graph state.
    """
    update = update or {}
    events = update.get("trace") or []
    last = events[-1] if events else {}
    evt: dict[str, Any] = {
        "node": node,
        "engine": NODE_ENGINE.get(node, "deterministic"),
        "detail": last.get("detail", "completed"),
        "level": last.get("level", "info"),
        "ts": last.get("ts"),
    }
    for key in ("verified", "rejected", "repaired", "attempt"):
        if key in last:
            evt[key] = last[key]
    if "retry_count" in update:
        evt["retry_count"] = update["retry_count"]
    if calls and NODE_ENGINE.get(node) == "gemini":
        evt["model_used"] = calls[-1]["model_used"]
        evt["fallback_used"] = any(c["fallback_used"] for c in calls)
        evt["retries"] = sum(c["retries"] for c in calls)
    return evt


def error_info(exc: BaseException, timeout: float) -> dict[str, Any]:
    """Human-readable message + machine-readable ``kind`` / ``retryable`` for the UI."""
    if isinstance(exc, GeminiError):
        return {"message": str(exc), "kind": exc.kind, "retryable": exc.retryable}
    if isinstance(exc, LLMError):
        return {"message": f"LLM error: {exc}", "kind": "llm", "retryable": True}
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return {
            "message": f"The audit timed out after {timeout:.0f}s. Gemini may be overloaded - retry in a moment.",
            "kind": "timeout", "retryable": True,
        }
    if isinstance(exc, GraphRecursionError):
        return {"message": "The audit graph exceeded its step limit and was stopped safely.", "kind": "internal", "retryable": False}
    return {"message": "Internal error while running the audit.", "kind": "internal", "retryable": True}


def _sse(event: str, payload: dict[str, Any]) -> dict[str, str]:
    return {"event": event, "data": json.dumps(payload, default=str)}


# --------------------------------------------------------------------------- #
# App factory
# --------------------------------------------------------------------------- #


def create_app(
    llm: Optional[LLMClient] = None,
    db_path: Optional[str] = None,
    chat_factory: Optional[Callable[[str, float], Any]] = None,
    sleep: Optional[Callable[[float], None]] = None,
) -> FastAPI:
    """Build the FastAPI app.

    ``llm`` injects a whole fake LLM client; ``chat_factory`` / ``sleep`` instead inject a fake chat
    model (and no-op backoff) beneath the real retry / fallback layer - both are for tests.
    """
    path = db_path or os.getenv("SUBTRAP_DB_PATH", "subtrap_checkpoints.sqlite")
    run_timeout = float(os.getenv("AUDIT_TIMEOUT_SECONDS", "300"))

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with AsyncSqliteSaver.from_conn_string(path) as saver:
            app.state.graph = build_graph(llm or RoutedLLM(chat_factory, sleep), saver)  # compiled once
            app.state.needs_key = llm is None
            app.state.llm_usage = OrderedDict()  # thread_id -> usage summary (metadata only, never credentials)
            logger.info("Graph compiled; checkpoints at %s", path)
            yield

    app = FastAPI(title="SubTrap Auditor API", version="1.2.0", lifespan=lifespan)
    origins = [o.strip() for o in os.getenv("CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173").split(",") if o.strip()]
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["GET", "POST"], allow_headers=["*"])

    def remember_usage(app_: FastAPI, thread_id: str, summary: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        store: OrderedDict = app_.state.llm_usage
        merged = merge_summaries(store.get(thread_id), summary)
        if merged is not None:
            store[thread_id] = merged
            store.move_to_end(thread_id)
            while len(store) > USAGE_STORE_SIZE:
                store.popitem(last=False)
        return merged

    @app.exception_handler(LLMError)
    async def llm_error_handler(_: Request, exc: LLMError) -> JSONResponse:
        info = error_info(exc, run_timeout)
        return JSONResponse(status_code=502, content={"detail": info["message"], "kind": info["kind"], "retryable": info["retryable"]})

    @app.exception_handler(Exception)
    async def unhandled_handler(_: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled error", exc_info=exc)
        return JSONResponse(status_code=500, content={"detail": "Internal server error."})

    def require_key(request: Request, settings: LLMSettings) -> None:
        if request.app.state.needs_key and not settings.api_key:
            raise HTTPException(status_code=400, detail="Gemini API key required: set GEMINI_API_KEY on the server or send X-Gemini-Api-Key.")

    @app.get("/api/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/config", response_model=ConfigOut)
    async def get_config() -> ConfigOut:
        rt = llm_runtime_from_env()
        return ConfigOut(
            has_server_key=bool(_env_key()),
            default_model=os.getenv("GEMINI_MODEL", DEFAULT_MODEL),
            fallback_model=rt.fallback_model,
            models=list(AVAILABLE_MODELS),
            action_types=list(ACTION_TYPES),
            max_repair_attempts=MAX_RETRIES,
            llm_request_timeout_seconds=rt.timeout,
            llm_max_retries=rt.max_retries,
            input_budget_chars=rt.doc_budget_chars,
        )

    @app.get("/api/samples", response_model=list[SampleOut])
    async def get_samples() -> list[SampleOut]:
        return [SampleOut(name=n, kind="html" if detect_html(t) else "text", text=t) for n, t in SAMPLES.items()]

    @app.post("/api/audit/stream")
    async def stream_audit(
        body: AuditRequest,
        request: Request,
        x_gemini_api_key: Optional[str] = Header(default=None),
    ) -> EventSourceResponse:
        settings = resolve_settings(x_gemini_api_key, body.model)
        require_key(request, settings)
        graph = request.app.state.graph
        thread_id = str(uuid.uuid4())
        config = make_config(thread_id)
        budget = llm_runtime_from_env().doc_budget_chars

        async def events() -> AsyncIterator[dict[str, str]]:
            usage = new_usage(settings)
            _llm_settings.set(settings)  # both visible to the node threads spawned below
            llm_usage_var.set(usage)
            yield _sse("thread", {"thread_id": thread_id})
            for notice in input_notices(body.text, budget):
                yield _sse("notice", notice)
            stream = None
            consumed = 0
            try:
                deadline = time.monotonic() + run_timeout
                stream = graph.astream({"raw_input": body.text}, config, stream_mode="updates").__aiter__()
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise asyncio.TimeoutError()
                    try:
                        chunk = await asyncio.wait_for(stream.__anext__(), timeout=remaining)
                    except StopAsyncIteration:
                        break
                    calls = usage.calls_since(consumed)
                    consumed += len(calls)
                    for node, update in chunk.items():
                        if node != "__interrupt__":
                            yield _sse("node", node_event(node, update, calls))

                snap = await load_snapshot(graph, thread_id)
                if snap is None:
                    raise RuntimeError("Run finished but no state was checkpointed.")
                summary = remember_usage(request.app, thread_id, usage.summary())
                snap["llm"] = summary
                yield _sse("result", snap)
                if snap["status"] == "error":
                    yield _sse("error", {"message": snap.get("error") or "The audit failed.", "kind": "audit", "retryable": False,
                                         "thread_id": thread_id, "llm": summary})
                else:
                    yield _sse("status", {
                        "thread_id": thread_id,
                        "status": snap["status"],
                        "retry_count": snap["retry_count"],
                        "verified": len(snap["verified_findings"]),
                        "rejected": len(snap["rejection_log"]),
                        "repaired": len(snap["repaired_findings"]),
                        "model_used": summary and summary.get("model_used"),
                        "fallback_used": bool(summary and summary.get("fallback_used")),
                    })
            except asyncio.CancelledError:
                logger.info("Client disconnected; audit %s cancelled", thread_id)
                raise
            except Exception as exc:
                if isinstance(exc, LLMError):
                    logger.warning("Audit %s failed: %s", thread_id, exc)
                else:
                    logger.exception("Audit stream failed (thread %s)", thread_id)
                summary = remember_usage(request.app, thread_id, usage.summary())
                yield _sse("error", {**error_info(exc, run_timeout), "thread_id": thread_id, "llm": summary})
            finally:
                if stream is not None:
                    try:
                        await stream.aclose()
                    except BaseException:  # noqa: BLE001 - best-effort cleanup
                        pass

        return EventSourceResponse(
            events(), ping=SSE_PING_SECONDS, headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
        )

    @app.get("/api/audit/{thread_id}", response_model=AuditSnapshot)
    async def get_audit(request: Request, thread_id: str = Path(pattern=THREAD_ID_PATTERN)) -> dict[str, Any]:
        snap = await load_snapshot(request.app.state.graph, thread_id)
        if snap is None:
            raise HTTPException(status_code=404, detail="Unknown thread_id.")
        snap["llm"] = request.app.state.llm_usage.get(thread_id)
        return snap

    @app.post("/api/audit/{thread_id}/approve", response_model=ApproveResponse)
    async def approve(
        body: ApproveRequest,
        request: Request,
        thread_id: str = Path(pattern=THREAD_ID_PATTERN),
        x_gemini_api_key: Optional[str] = Header(default=None),
    ) -> ApproveResponse:
        """Resume the paused graph. If a previous drafting attempt failed (graph stranded right
        before ``action_drafter``), the same endpoint retries it using the stored approval."""
        graph = request.app.state.graph
        snap = await load_snapshot(graph, thread_id)
        if snap is None:
            raise HTTPException(status_code=404, detail="Unknown thread_id.")

        retry_drafting = (
            snap["status"] == "running" and snap["next_nodes"] == ["action_drafter"] and bool(snap.get("approval"))
        )
        if snap["status"] != "paused_for_approval" and not retry_drafting:
            raise HTTPException(status_code=409, detail=f"Thread is not awaiting approval (status: {snap['status']}).")
        if retry_drafting and body.cancelled:
            raise HTTPException(status_code=409, detail="Drafting was already approved; it can only be retried.")

        valid_ids = {f["id"] for f in snap["verified_findings"]}
        unknown = [i for i in body.selected_ids if i not in valid_ids]
        if unknown:
            raise HTTPException(status_code=422, detail=f"Unknown finding id(s): {', '.join(unknown)}")

        settings = resolve_settings(x_gemini_api_key, body.model)
        if retry_drafting:
            require_key(request, settings)
            graph_input: Any = None  # continue from the checkpoint with the stored approval
        elif body.cancelled:
            graph_input = Command(resume={"cancelled": True, "selected_ids": []})
        else:
            require_key(request, settings)
            graph_input = Command(resume={
                "cancelled": False,
                "selected_ids": list(dict.fromkeys(body.selected_ids)),
                "action_type": body.action_type,
                "sender_name": body.sender_name,
                "company_name": body.company_name,
            })

        usage = new_usage(settings)  # fresh circuit breaker for the drafting step
        _llm_settings.set(settings)
        llm_usage_var.set(usage)
        try:
            await asyncio.wait_for(graph.ainvoke(graph_input, make_config(thread_id)), timeout=run_timeout)
        except (asyncio.TimeoutError, TimeoutError):
            raise HTTPException(status_code=504, detail="Drafting timed out. Your approval is saved - try again.")
        finally:
            remember_usage(request.app, thread_id, usage.summary())

        final = await load_snapshot(graph, thread_id)
        assert final is not None
        final["llm"] = request.app.state.llm_usage.get(thread_id)
        return ApproveResponse(status=final["status"], notice=final.get("drafted_notice"), snapshot=AuditSnapshot(**final))

    return app


app = create_app()

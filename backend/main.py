"""FastAPI backend for SubTrap Auditor.

* The LangGraph is compiled ONCE in the lifespan hook with an ``AsyncSqliteSaver``
  (kept intentionally; PostgreSQL owns users / history / reports).
* The Gemini key / model never enter graph state or checkpoints: ``RoutedLLM`` reads them
  from a request-scoped ``ContextVar`` and builds a ``ResilientGeminiClient`` (capped
  retries, backoff, explicit timeouts - see ``backend/llm.py``). The key is supplied by the
  SERVER environment only; clients never send one.
* Audits execute once in a background task that publishes real node events to
  ``backend/hub.py``. The SSE stream and the authenticated WebSocket subscribe to the same
  hub, so progress reflects actual LangGraph execution and is never fabricated. Disconnecting
  does NOT cancel a running audit; results persist to PostgreSQL.
* Every audit endpoint authenticates the user from a verified JWT and scopes data to that
  user's id (never a client-supplied id).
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

import jwt as pyjwt
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Path, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.errors import GraphRecursionError
from langgraph.types import Command
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

from src.graph import AVAILABLE_MODELS, DEFAULT_MODEL, LLMClient, LLMError, build_graph, draft_notice, make_config
from src.state import ACTION_TYPES, ENGINE_LLM, ENGINE_PYTHON, ENGINES, MAX_RETRIES, RULESET_VERSION, SCHEMA_VERSION
from src.verifier import content_hash

from .auth import (
    JwtConfig,
    LoginRequest,
    SignupRequest,
    TokenResponse,
    UserOut,
    find_user_by_login,
    get_current_user,
    hash_password,
    public_user,
    verify_password,
)
from .db import Base, AuditRun, User as UserModel, default_database_url, make_engine, make_session_factory
from .hub import AuditHub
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
    AuditDetailResponse,
    AuditHistoryResponse,
    AuditRequest,
    AuditSnapshot,
    ConfigOut,
    GeminiToggleRequest,
)
from .store import (
    cache_get,
    cache_model_id,
    cache_put,
    create_audit,
    derive_title,
    get_audit_row,
    gemini_enabled as load_gemini_flag,
    history_item,
    list_audits,
    mark_audit_error,
    set_gemini_enabled,
    update_audit,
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
    "deterministic_investigator": "deterministic",
    "clause_investigator": "gemini",
    "quote_verifier": "deterministic",
    "citation_repair": "gemini",  # label reflects the LLM relocation step; python runs snap deterministically
    "risk_scorer": "deterministic",
    "human_approval_gate": "human",
    "action_drafter": "gemini",
}


def node_engine_for(node: str, engine: str) -> str:
    """Engine-accurate badge for a pipeline stage.

    ``citation_repair`` is presented as the Gemini LLM relocation step for ``llm`` runs and
    as deterministic snapping for ``python`` runs; ``action_drafter`` likewise. Investigator
    stages only ever appear for their own engine (the graph routes on ``engine``), so their
    labels can never leak across engines.
    """
    if node == "citation_repair":
        return "gemini" if engine == ENGINE_LLM else "deterministic"
    if node == "action_drafter":
        return "gemini" if engine == ENGINE_LLM else "deterministic"
    return NODE_ENGINE.get(node, "deterministic")
PROGRESS_LABELS = {
    "ingest_parser": "Parsing input and extracting DOM signals",
    "audit_planner": "Planning targeted audit checks",
    "deterministic_investigator": "Applying deterministic subscription-trap rules",
    "clause_investigator": "Analyzing clauses for subscription traps",
    "quote_verifier": "Verifying quoted evidence against the source",
    "citation_repair": "Normalizing and repairing shifted citations",
    "risk_scorer": "Evaluating risk and computing the friction score",
    "human_approval_gate": "Awaiting human approval",
    "action_drafter": "Generating the final report and notice",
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


def resolve_settings(model: Optional[str]) -> LLMSettings:
    """Server-side credentials only: the key never travels with a client request."""
    return LLMSettings(api_key=_env_key(), model=model or os.getenv("GEMINI_MODEL", DEFAULT_MODEL))


def new_usage(settings: LLMSettings) -> LLMUsage:
    """Fresh per-request usage tracker for the configured primary model."""
    return LLMUsage(settings.model)


class RoutedLLM:
    """``LLMClient`` that builds a ``ResilientGeminiClient`` from the current request's settings.

    Transient 503 / 504 / 429 / timeout errors are retried (max 2 retries, ~1s then ~2s backoff);
    auth / bad-request errors fail fast. There is no fallback model: an exhausted primary model
    surfaces as a retryable error. No sampling parameters are sent to Gemini.
    """

    def __init__(
        self,
        chat_factory: Optional[Callable[[str, float], Any]] = None,
        sleep: Optional[Callable[[float], None]] = None,
    ) -> None:
        self._chat_factory = chat_factory
        self._sleep = sleep

    def structured(self, schema: Type[T], system: str, user: str) -> T:
        settings = _llm_settings.get() or resolve_settings(None)
        if not settings.api_key:
            raise GeminiAuthError("No Gemini API key configured on the server (set GEMINI_API_KEY).")
        rt = llm_runtime_from_env()
        extra: dict[str, Any] = {}
        if self._sleep is not None:
            extra["sleep"] = self._sleep
        client = ResilientGeminiClient(
            settings.api_key,
            settings.model,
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
    "engine", "is_html", "error", "retry_count", "friction_score", "risk_grade", "severity_breakdown",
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
    data.update(
        thread_id=thread_id,
        status=status,
        engine=values.get("engine") or ENGINE_LLM,
        pending_approval=pending,
        next_nodes=list(snap.next or ()),
    )
    return AuditSnapshot(**data).model_dump()


def node_event(node: str, update: Optional[dict[str, Any]], engine: str = ENGINE_LLM) -> dict[str, Any]:
    """Convert a LangGraph ``updates`` chunk into a compact progress payload.

    Only user-meaningful stage information is included; runtime diagnostics
    (model/retry metadata, worker internals) stay server-side. Stage badges are
    engine-accurate: the rule-based investigator only appears on ``python`` runs,
    the Gemini investigator only on ``llm`` runs, and citation repair is labelled
    Gemini LLM for ``llm`` runs / deterministic snapping for ``python`` runs.
    """
    update = update or {}
    events = update.get("trace") or []
    last = events[-1] if events else {}
    evt: dict[str, Any] = {
        "node": node,
        "engine": node_engine_for(node, engine),
        "detail": last.get("detail", "completed"),
        "level": last.get("level", "info"),
    }
    for key in ("verified", "rejected", "repaired"):
        if key in last:
            evt[key] = last[key]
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
    db_url: Optional[str] = None,
    jwt_secret: Optional[str] = None,
    chat_factory: Optional[Callable[[str, float], Any]] = None,
    sleep: Optional[Callable[[float], None]] = None,
) -> FastAPI:
    """Build the FastAPI app.

    ``llm`` injects a whole fake LLM client; ``chat_factory`` / ``sleep`` instead inject a fake chat
    model (and no-op backoff) beneath the real retry layer - both are for tests. ``db_url`` overrides
    ``DATABASE_URL`` and ``jwt_secret`` overrides ``JWT_SECRET`` (tests use both).
    """
    path = db_path or os.getenv("SUBTRAP_DB_PATH", "subtrap_checkpoints.sqlite")
    run_timeout = float(os.getenv("AUDIT_TIMEOUT_SECONDS", "300"))
    # Tests pass an explicit db_url; production resolves DATABASE_URL only when the app
    # actually starts (uvicorn), so importing `backend.main` never requires a reachable
    # PostgreSQL server or the psycopg driver to be importable.
    engine = make_engine(db_url) if db_url else None
    session_factory = make_session_factory(engine) if engine is not None else None
    jwt_cfg = JwtConfig(secret=jwt_secret or os.getenv("JWT_SECRET") or "insecure-dev-secret-change-me",
                        expire_minutes=int(os.getenv("JWT_EXPIRE_MINUTES", "60")))
    if jwt_cfg.secret == "insecure-dev-secret-change-me":
        logger.warning("JWT_SECRET is not set - using an insecure development default. Set JWT_SECRET in production.")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        runtime_engine = engine
        if runtime_engine is None:
            runtime_engine = make_engine(default_database_url())
        runtime_sessions = session_factory or make_session_factory(runtime_engine)
        await asyncio.to_thread(Base.metadata.create_all, runtime_engine)
        app.state.session_factory = runtime_sessions
        app.state.jwt = jwt_cfg
        app.state.tasks = {}
        async with AsyncSqliteSaver.from_conn_string(path) as saver:
            app.state.graph = build_graph(llm or RoutedLLM(chat_factory, sleep), saver)  # compiled once
            app.state.needs_key = llm is None
            app.state.llm_usage = OrderedDict()  # thread_id -> usage summary (metadata only, never credentials)
            app.state.hub = AuditHub()
            logger.info("Graph compiled; checkpoints at %s; relational store initialised", path)
            yield
        for task in list(app.state.tasks.values()):
            task.cancel()
        runtime_engine.dispose()

    app = FastAPI(title="SubTrap Auditor API", version="2.0.0", lifespan=lifespan)
    app.state.session_factory = session_factory  # None until startup when no db_url was injected
    app.state.jwt = jwt_cfg
    app.state.tasks = {}
    origins = [o.strip() for o in os.getenv("CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173").split(",") if o.strip()]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )

    def remember_usage(app_: FastAPI, thread_id: str, summary: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        store: OrderedDict = app_.state.llm_usage
        merged = merge_summaries(store.get(thread_id), summary)
        if merged is not None:
            store[thread_id] = merged
            store.move_to_end(thread_id)
            while len(store) > USAGE_STORE_SIZE:
                store.popitem(last=False)
        return merged

    async def require_owned_audit(request: Request, thread_id: str, user: UserModel) -> AuditRun:
        """Load the audit row and enforce ownership; audits are invisible to other users."""
        row = await asyncio.to_thread(get_audit_row, request.app.state.session_factory, thread_id)
        if row is None or row.user_id != user.id:
            raise HTTPException(status_code=404, detail="Unknown thread_id.")
        return row

    def gemini_flag_sync(request: Request) -> bool:
        return load_gemini_flag(request.app.state.session_factory)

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
            raise HTTPException(
                status_code=400,
                detail="Gemini API key required: set GEMINI_API_KEY in the server environment.",
            )

    def ensure_gemini_enabled(request: Request) -> None:
        """When Gemini is disabled server-side, fail loudly instead of degrading."""
        if not gemini_flag_sync(request):
            raise HTTPException(
                status_code=409,
                detail="Gemini-powered auditing is disabled by the server configuration. Enable the Gemini toggle to run audits.",
            )

    # ------------------------------------------------------------------ auth #

    @app.post("/api/auth/signup", response_model=TokenResponse, status_code=201)
    def signup(body: SignupRequest, request: Request) -> TokenResponse:
        factory = request.app.state.session_factory
        if find_user_by_login(factory, body.username) is not None:
            raise HTTPException(status_code=409, detail="Username is already taken.")
        if find_user_by_login(factory, body.email) is not None:
            raise HTTPException(status_code=409, detail="Email is already registered.")
        user = UserModel(
            username=body.username,
            email=body.email.lower(),
            password_hash=hash_password(body.password),
        )
        with factory() as session:
            session.add(user)
            session.commit()
            session.refresh(user)
        return request.app.state.jwt.issue(user)

    @app.post("/api/auth/login", response_model=TokenResponse)
    def login(body: LoginRequest, request: Request) -> TokenResponse:
        factory = request.app.state.session_factory
        user = find_user_by_login(factory, body.username)  # matches username or email
        if user is None or not verify_password(body.password, user.password_hash):
            raise HTTPException(status_code=401, detail="Invalid credentials.")
        return request.app.state.jwt.issue(user)

    @app.post("/api/auth/logout")
    async def logout(_: UserModel = Depends(get_current_user)) -> dict[str, str]:
        # Stateless tokens: the client discards the token (see README limitations).
        return {"detail": "Logged out."}

    @app.get("/api/auth/me", response_model=UserOut)
    async def me(user: UserModel = Depends(get_current_user)) -> UserOut:
        return public_user(user)

    # ------------------------------------------------------------ config ---- #

    @app.get("/api/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/config", response_model=ConfigOut)
    async def get_config(request: Request) -> ConfigOut:
        rt = llm_runtime_from_env()
        return ConfigOut(
            has_server_key=bool(_env_key()),
            default_model=os.getenv("GEMINI_MODEL", DEFAULT_MODEL),
            models=list(AVAILABLE_MODELS),
            action_types=list(ACTION_TYPES),
            max_repair_attempts=MAX_RETRIES,
            input_budget_chars=rt.doc_budget_chars,
            gemini_enabled=await asyncio.to_thread(gemini_flag_sync, request),
            engines=list(ENGINES),
            ruleset_version=RULESET_VERSION,
            schema_version=SCHEMA_VERSION,
        )

    @app.post("/api/settings/gemini", response_model=dict)
    async def toggle_gemini(
        body: GeminiToggleRequest,
        request: Request,
        user: UserModel = Depends(get_current_user),
    ) -> dict[str, Any]:
        effective = await asyncio.to_thread(set_gemini_enabled, request.app.state.session_factory, body.enabled)
        logger.info("Gemini toggled to %s by user %s", effective, user.username)
        return {"gemini_enabled": effective}

    # ------------------------------------------------------------- audits -- #

    async def run_audit_task(app: FastAPI, thread_id: str, text: str, settings: LLMSettings, engine: str, user_id: Any, text_sha: str) -> None:
        """Execute the audit once and publish every real LangGraph stage to the hub."""
        hub: AuditHub = app.state.hub
        usage = new_usage(settings)
        graph = app.state.graph
        budget = llm_runtime_from_env().doc_budget_chars
        _llm_settings.set(settings)
        llm_usage_var.set(usage)
        hub.publish(thread_id, {"event": "thread", "data": {"thread_id": thread_id, "engine": engine}})
        for notice in input_notices(text, budget):
            hub.publish(thread_id, {"event": "notice", "data": notice})
        stream = None
        try:
            deadline = time.monotonic() + run_timeout
            stream = graph.astream({"raw_input": text, "engine": engine}, make_config(thread_id), stream_mode="updates").__aiter__()
            consumed = 0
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
                        hub.publish(thread_id, {"event": "node", "data": node_event(node, update, engine)})

            snap = await load_snapshot(graph, thread_id)
            if snap is None:
                raise RuntimeError("Run finished but no state was checkpointed.")
            summary = remember_usage(app, thread_id, usage.summary())
            snap["model_used"] = summary and summary.get("model_used")
            await asyncio.to_thread(update_audit, app.state.session_factory, thread_id, snap)
            hub.publish(thread_id, {"event": "result", "data": snap})
            if snap["status"] == "error":
                info = {"message": snap.get("error") or "The audit failed.", "kind": "audit", "retryable": False}
                await asyncio.to_thread(mark_audit_error, app.state.session_factory, thread_id, info["message"])
                hub.publish(thread_id, {"event": "error", "data": {**info, "thread_id": thread_id}})
            else:
                cached_payload = {k: v for k, v in snap.items()
                                  if k not in ("approval", "drafted_notice", "pending_approval", "next_nodes", "cached")}
                cached_payload["status"] = "paused_for_approval"
                await asyncio.to_thread(
                    cache_put, app.state.session_factory, user_id, text_sha, engine,
                    cache_model_id(engine, settings.model if engine == ENGINE_LLM else None), cached_payload,
                )
                hub.publish(thread_id, {"event": "status", "data": {
                    "thread_id": thread_id,
                    "status": snap["status"],
                    "engine": engine,
                    "verified": len(snap["verified_findings"]),
                    "rejected": len(snap["rejection_log"]),
                    "repaired": len(snap["repaired_findings"]),
                    "model_used": snap.get("model_used"),
                }})
        except asyncio.CancelledError:
            logger.info("Audit %s task cancelled", thread_id)
            raise
        except Exception as exc:
            if isinstance(exc, LLMError):
                logger.warning("Audit %s failed: %s", thread_id, exc)
            else:
                logger.exception("Audit task failed (thread %s)", thread_id)
            remember_usage(app, thread_id, usage.summary())
            info = error_info(exc, run_timeout)
            await asyncio.to_thread(mark_audit_error, app.state.session_factory, thread_id, info["message"])
            hub.publish(thread_id, {"event": "error", "data": {**info, "thread_id": thread_id}})
        finally:
            if stream is not None:
                try:
                    await stream.aclose()
                except BaseException:  # noqa: BLE001 - best-effort cleanup
                    pass
            hub.close(thread_id)

    @app.post("/api/audit/stream")
    async def stream_audit(
        body: AuditRequest,
        request: Request,
        user: UserModel = Depends(get_current_user),
    ) -> EventSourceResponse:
        engine = body.engine or ENGINE_LLM
        settings = resolve_settings(body.model)
        if engine == ENGINE_LLM:
            # Explicit engine choice: fail loudly when Gemini is unavailable, never silently
            # fall back to the deterministic pipeline.
            ensure_gemini_enabled(request)
            require_key(request, settings)
        graph = request.app.state.graph
        hub: AuditHub = request.app.state.hub
        thread_id = str(uuid.uuid4())
        title = derive_title(body.text)
        text_sha = content_hash(body.text)
        model_id = cache_model_id(engine, settings.model if engine == ENGINE_LLM else None)

        cached_snapshot: Optional[dict[str, Any]] = None
        if not body.force_rerun:
            cached_snapshot = await asyncio.to_thread(
                cache_get, request.app.state.session_factory, user.id, text_sha, engine, model_id
            )

        if cached_snapshot is not None:
            snap = dict(cached_snapshot)
            snap.update(thread_id=thread_id, engine=engine, cached=True, model_used=cached_snapshot.get("model_used"),
                        status="paused_for_approval", next_nodes=[], approval=None, drafted_notice=None, retry_count=cached_snapshot.get("retry_count", 0))
            snap["pending_approval"] = cached_snapshot.get("pending_approval") or {
                "type": "approval_request",
                "verified_findings": snap.get("verified_findings", []),
                "action_types": list(ACTION_TYPES),
            }
            await asyncio.to_thread(
                create_audit, request.app.state.session_factory, user.id, thread_id, title, engine,
                snap.get("model_used"), True, body.text,
            )
            await asyncio.to_thread(update_audit, request.app.state.session_factory, thread_id, snap)  # persist the paused report row
            hub.publish(thread_id, {"event": "thread", "data": {"thread_id": thread_id, "engine": engine}})
            hub.publish(thread_id, {"event": "result", "data": snap})
            hub.publish(thread_id, {"event": "status", "data": {
                "thread_id": thread_id, "status": snap["status"], "engine": engine, "cached": True,
                "verified": len(snap.get("verified_findings", [])),
                "rejected": len(snap.get("rejection_log", [])),
                "repaired": len(snap.get("repaired_findings", [])),
                "model_used": snap.get("model_used"),
            }})
            hub.close(thread_id)
        else:
            await asyncio.to_thread(
                create_audit, request.app.state.session_factory, user.id, thread_id, title, engine,
                settings.model if engine == ENGINE_LLM else None, False, body.text,
            )
            task = asyncio.create_task(run_audit_task(request.app, thread_id, body.text, settings, engine, user.id, text_sha))
            request.app.state.tasks[thread_id] = task
            task.add_done_callback(lambda _: request.app.state.tasks.pop(thread_id, None))

        async def events() -> AsyncIterator[dict[str, str]]:
            seen: set[str] = set()

            def emit(event: dict[str, Any]) -> Optional[dict[str, str]]:
                key = json.dumps(event, default=str, sort_keys=True)
                if key in seen:
                    return None
                seen.add(key)
                return _sse(event["event"], event["data"])

            async with hub.subscribe(thread_id) as queue:
                for event in hub.replay(thread_id):  # subscribe first, then replay: nothing is missed
                    frame = emit(event)
                    if frame is not None:
                        yield frame
                if queue is None or hub.is_closed(thread_id):
                    return
                while True:
                    event = await queue.get()
                    frame = emit(event)
                    if frame is not None:
                        yield frame
                    if event.get("event") in ("status", "error"):
                        break

        return EventSourceResponse(
            events(), ping=SSE_PING_SECONDS, headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
        )

    @app.get("/api/audits", response_model=AuditHistoryResponse)
    async def list_history(
        request: Request,
        limit: int = Query(10, ge=1, le=50),
        offset: int = Query(0, ge=0),
        user: UserModel = Depends(get_current_user),
    ) -> AuditHistoryResponse:
        rows, total = await asyncio.to_thread(list_audits, request.app.state.session_factory, user.id, limit, offset)
        return AuditHistoryResponse(items=[history_item(r) for r in rows], total=total, limit=limit, offset=offset)

    @app.get("/api/audits/{thread_id}", response_model=AuditDetailResponse)
    async def get_history_detail(
        request: Request,
        thread_id: str = Path(pattern=THREAD_ID_PATTERN),
        user: UserModel = Depends(get_current_user),
    ) -> AuditDetailResponse:
        row = await require_owned_audit(request, thread_id, user)
        snap = await load_snapshot(request.app.state.graph, thread_id)
        if snap is None:
            snap = row.snapshot
        else:
            snap["model_used"] = snap.get("model_used") or row.model_used
            await asyncio.to_thread(update_audit, request.app.state.session_factory, thread_id, snap)
        # Full input text for this exact run (thread-keyed); legacy rows may return null.
        return AuditDetailResponse(item=history_item(row), snapshot=snap, input_text=row.input_text)

    @app.get("/api/audit/{thread_id}", response_model=AuditSnapshot)
    async def get_audit(
        request: Request,
        thread_id: str = Path(pattern=THREAD_ID_PATTERN),
        user: UserModel = Depends(get_current_user),
    ) -> dict[str, Any]:
        row = await require_owned_audit(request, thread_id, user)
        snap = await load_snapshot(request.app.state.graph, thread_id)
        if snap is None:
            snap = row.snapshot
        if snap is None:
            raise HTTPException(status_code=404, detail="Unknown thread_id.")
        snap["model_used"] = snap.get("model_used") or row.model_used
        return snap

    @app.post("/api/audit/{thread_id}/approve", response_model=ApproveResponse)
    async def approve(
        body: ApproveRequest,
        request: Request,
        thread_id: str = Path(pattern=THREAD_ID_PATTERN),
        user: UserModel = Depends(get_current_user),
    ) -> ApproveResponse:
        """Resume the paused graph. If a previous drafting attempt failed (graph stranded right
        before ``action_drafter``), the same endpoint retries it using the stored approval.
        Cache-served threads (no live checkpoint) draft directly from the persisted report."""
        row = await require_owned_audit(request, thread_id, user)
        graph = request.app.state.graph
        hub: AuditHub = request.app.state.hub
        snap = await load_snapshot(graph, thread_id)
        engine = (snap or {}).get("engine") or row.engine or ENGINE_LLM

        if snap is None and row.snapshot is not None:
            # Cached report: approve against the persisted findings without a live graph run.
            cached = dict(row.snapshot)
            verified = cached.get("verified_findings", [])
            valid_ids = {f["id"] for f in verified}
            unknown = [i for i in body.selected_ids if i not in valid_ids]
            if unknown:
                raise HTTPException(status_code=422, detail=f"Unknown finding id(s): {', '.join(unknown)}")
            if cached.get("status") not in ("paused_for_approval", "running"):
                raise HTTPException(status_code=409, detail=f"Thread is not awaiting approval (status: {cached.get('status')}).")
            if body.cancelled or not body.selected_ids:
                approval = {"cancelled": True, "reason": "User declined or selected nothing.", "selected_ids": []}
                notice = None
                status_value = "completed"
            else:
                approval = {
                    "cancelled": False,
                    "selected_ids": list(dict.fromkeys(body.selected_ids)),
                    "action_type": body.action_type,
                    "sender_name": body.sender_name,
                    "company_name": body.company_name,
                }
                if engine == ENGINE_LLM:
                    ensure_gemini_enabled(request)
                    settings = resolve_settings(body.model)
                    require_key(request, settings)
                    usage = new_usage(settings)
                    _llm_settings.set(settings)
                    llm_usage_var.set(usage)
                    drafting_llm: LLMClient = llm if llm is not None else RoutedLLM(chat_factory, sleep)
                    try:
                        notice = await asyncio.to_thread(draft_notice, approval, verified, drafting_llm)
                    finally:
                        remember_usage(request.app, thread_id, usage.summary())
                else:
                    notice = draft_notice(approval, verified, None)
                status_value = "completed"
            final = dict(cached)
            final.update(thread_id=thread_id, engine=engine, status=status_value,
                         approval=approval, drafted_notice=notice, next_nodes=[], cached=True)
            final["model_used"] = cached.get("model_used") or row.model_used
            await asyncio.to_thread(update_audit, request.app.state.session_factory, thread_id, final)
            hub.publish(thread_id, {"event": "result", "data": final})
            hub.publish(thread_id, {"event": "status", "data": {
                "thread_id": thread_id, "status": status_value, "engine": engine, "cached": True,
                "model_used": final.get("model_used"), "verified": len(final.get("verified_findings", [])),
                "rejected": len(final.get("rejection_log", [])), "repaired": len(final.get("repaired_findings", []))}})
            hub.close(thread_id)
            return ApproveResponse(status=status_value, engine=engine, notice=notice, snapshot=AuditSnapshot(**final))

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

        settings = resolve_settings(body.model)
        needs_llm = engine == ENGINE_LLM and not body.cancelled
        if needs_llm:
            ensure_gemini_enabled(request)
            require_key(request, settings)
        if retry_drafting:
            graph_input: Any = None  # continue from the checkpoint with the stored approval
        elif body.cancelled:
            graph_input = Command(resume={"cancelled": True, "selected_ids": []})
        else:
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
        hub.publish(thread_id, {"event": "node", "data": {
            "node": "action_drafter", "engine": "gemini" if needs_llm else "deterministic",
            "detail": "Drafting the approved notice", "level": "info"}})
        try:
            await asyncio.wait_for(graph.ainvoke(graph_input, make_config(thread_id)), timeout=run_timeout)
        except (asyncio.TimeoutError, TimeoutError):
            raise HTTPException(status_code=504, detail="Drafting timed out. Your approval is saved - try again.")
        finally:
            remember_usage(request.app, thread_id, usage.summary())

        final = await load_snapshot(graph, thread_id)
        assert final is not None
        summary = request.app.state.llm_usage.get(thread_id)
        final["model_used"] = summary and summary.get("model_used")
        final["engine"] = engine
        await asyncio.to_thread(update_audit, request.app.state.session_factory, thread_id, final)
        hub.publish(thread_id, {"event": "result", "data": final})
        hub.publish(thread_id, {"event": "status", "data": {
            "thread_id": thread_id, "status": final["status"], "engine": engine,
            "model_used": final.get("model_used"),
            "verified": len(final["verified_findings"]), "rejected": len(final["rejection_log"]),
            "repaired": len(final["repaired_findings"])}})
        hub.close(thread_id)
        return ApproveResponse(status=final["status"], engine=engine, notice=final.get("drafted_notice"), snapshot=AuditSnapshot(**final))


    # --------------------------------------------------------- websockets -- #

    async def ws_current_user(request_app: FastAPI, token: str) -> Optional[UserModel]:
        """Authenticate a WebSocket connection from its query-string JWT."""
        try:
            payload = request_app.state.jwt.decode(token)
            user_id = uuid.UUID(str(payload.get("sub", "")))
        except (pyjwt.ExpiredSignatureError, pyjwt.InvalidTokenError, ValueError):
            return None
        from .auth import get_user_by_id

        return await asyncio.to_thread(get_user_by_id, request_app.state.session_factory, user_id)

    @app.websocket("/api/ws/audits")
    async def audit_socket(websocket: WebSocket) -> None:
        token = websocket.query_params.get("token", "")
        thread_id = websocket.query_params.get("thread_id", "")
        app = websocket.app
        user = await ws_current_user(app, token) if token else None
        if user is None:
            await websocket.close(code=4401)
            return
        import re as _re

        if not _re.fullmatch(THREAD_ID_PATTERN, thread_id):
            await websocket.close(code=4400)
            return
        row = await asyncio.to_thread(get_audit_row, app.state.session_factory, thread_id)
        if row is None or row.user_id != user.id:
            await websocket.close(code=4404)  # other users' audits are indistinguishable from missing ones
            return

        await websocket.accept()
        hub: AuditHub = app.state.hub

        async def send_event(event: dict[str, Any]) -> None:
            payload = {"type": event["event"], "thread_id": thread_id, "data": event["data"]}
            if event["event"] == "node":
                payload["message"] = PROGRESS_LABELS.get(event["data"].get("node"), event["data"].get("detail"))
            await websocket.send_text(json.dumps(payload, default=str))

        try:
            seen: set[str] = set()
            async with hub.subscribe(thread_id) as queue:
                for event in hub.replay(thread_id):  # subscribe first, then replay
                    key = json.dumps(event, default=str, sort_keys=True)
                    if key in seen:
                        continue
                    seen.add(key)
                    await send_event(event)
                if queue is None or hub.is_closed(thread_id):
                    await websocket.send_text(json.dumps({"type": "closed", "thread_id": thread_id}))
                    return
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=15.0)
                    except asyncio.TimeoutError:
                        await websocket.send_text(json.dumps({"type": "ping", "thread_id": thread_id}))
                        continue
                    key = json.dumps(event, default=str, sort_keys=True)
                    if key in seen:
                        continue
                    seen.add(key)
                    await send_event(event)
                    if event.get("event") in ("status", "error"):
                        await websocket.send_text(json.dumps({"type": "closed", "thread_id": thread_id}))
                        return
            await websocket.send_text(json.dumps({"type": "closed", "thread_id": thread_id}))
        except WebSocketDisconnect:
            logger.debug("WebSocket subscriber disconnected from audit %s", thread_id)
        except Exception:  # noqa: BLE001 - never let one socket break the server
            logger.exception("WebSocket error on audit %s", thread_id)

    return app


app = create_app()
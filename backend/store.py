"""Audit persistence + history queries + the Gemini runtime toggle (app_settings).

All helpers are synchronous and short-lived: call them from async code via
``asyncio.to_thread`` so the event loop is never blocked on the database.
Ownership is always enforced by ``user_id`` looked up server-side.
"""
import hashlib
import logging
import os
import re
import uuid
from typing import Any, Optional

from sqlalchemy import func, select

from src.state import RULESET_VERSION, SCHEMA_VERSION
from src.verifier import content_hash
from .db import AppSetting, AuditCache, AuditRun, User

logger = logging.getLogger("subtrap.store")

GEMINI_ENABLED_KEY = "gemini_enabled"
_TITLE_RE = re.compile(r"\s+")


def derive_title(text: str, limit: int = 120) -> str:
    """Human-readable history title from the audited input (first meaningful line)."""
    for line in (text or "").splitlines():
        line = _TITLE_RE.sub(" ", line.replace("<", " ").replace(">", " ")).strip(" -–—•#\t")
        if len(line) >= 4:
            return line[:limit]
    return "Untitled audit"


# --------------------------------------------------------------------------- #
# Audit rows
# --------------------------------------------------------------------------- #


def create_audit(session_factory, user_id: uuid.UUID, thread_id: str, title: str, engine: str, model: Optional[str] = None, from_cache: bool = False, input_text: Optional[str] = None) -> None:
    """Insert one audit run row. Persistence is keyed strictly by ``thread_id`` (unique);
    ``title`` is display-only and never participates in lookups or upserts."""
    with session_factory() as session:
        session.add(AuditRun(
            thread_id=thread_id, user_id=user_id, title=title, engine=engine or "llm",
            status="running", model_used=model, from_cache=from_cache, input_text=input_text,
        ))
        session.commit()


def apply_snapshot_fields(row: AuditRun, snap: dict[str, Any]) -> None:
    row.status = snap.get("status") or row.status
    row.engine = snap.get("engine") or row.engine or "llm"
    row.friction_score = snap.get("friction_score")
    row.risk_grade = snap.get("risk_grade")
    row.model_used = snap.get("model_used", row.model_used)
    row.from_cache = bool(snap.get("cached", row.from_cache))
    row.severity_breakdown = snap.get("severity_breakdown") or {}
    row.category_breakdown = snap.get("category_breakdown") or {}
    row.snapshot = snap
    # ``input_text`` is write-once at run creation; snapshot updates never touch it.


def update_audit(session_factory, thread_id: str, snap: dict[str, Any]) -> None:
    """Upsert report fields for exactly one run, selected by ``thread_id`` (never by title)."""
    with session_factory() as session:
        row = session.execute(select(AuditRun).where(AuditRun.thread_id == thread_id)).scalar_one_or_none()
        if row is None:
            logger.warning("update_audit: no row for thread %s", thread_id)
            return
        apply_snapshot_fields(row, snap)
        session.commit()


def mark_audit_error(session_factory, thread_id: str, message: str) -> None:
    with session_factory() as session:
        row = session.execute(select(AuditRun).where(AuditRun.thread_id == thread_id)).scalar_one_or_none()
        if row is None:
            return
        row.status = "error"
        snapshot = dict(row.snapshot or {})
        snapshot.update(thread_id=thread_id, status="error", error=message)
        row.snapshot = snapshot
        session.commit()


def get_audit_row(session_factory, thread_id: str) -> Optional[AuditRun]:
    with session_factory() as session:
        row = session.execute(select(AuditRun).where(AuditRun.thread_id == thread_id)).scalar_one_or_none()
        if row is not None:
            session.expunge(row)
        return row


def list_audits(session_factory, user_id: uuid.UUID, limit: int, offset: int) -> tuple[list[AuditRun], int]:
    """The authenticated user's audits, newest first, plus the total count for pagination."""
    with session_factory() as session:
        total = session.execute(
            select(func.count()).select_from(AuditRun).where(AuditRun.user_id == user_id)
        ).scalar_one()
        rows = session.scalars(
            select(AuditRun)
            .where(AuditRun.user_id == user_id)
            .order_by(AuditRun.created_at.desc(), AuditRun.id.desc())
            .limit(limit)
            .offset(offset)
        ).all()
        for row in rows:
            session.expunge(row)
        return list(rows), total


def history_item(row: AuditRun) -> dict[str, Any]:
    return {
        "thread_id": row.thread_id,
        "title": row.title,
        "engine": row.engine or "llm",
        "status": row.status,
        "friction_score": row.friction_score,
        "risk_grade": row.risk_grade,
        "model_used": row.model_used,
        "from_cache": bool(row.from_cache),
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
        "severity_breakdown": row.severity_breakdown or {},
        "category_breakdown": row.category_breakdown or {},
    }


# --------------------------------------------------------------------------- #
# Content-hash result cache (deterministic re-runs)
# --------------------------------------------------------------------------- #


def audit_cache_key(user_id: uuid.UUID, text_sha256: str, engine: str, model_id: str) -> str:
    composite = "|".join([str(user_id), text_sha256, engine, RULESET_VERSION, SCHEMA_VERSION, model_id])
    return hashlib.sha256(composite.encode("utf-8")).hexdigest()


def cache_model_id(engine: str, model: Optional[str]) -> str:
    """Model provenance for the cache key: the LLM's model id, or the ruleset marker."""
    return (model or "") if engine == "llm" else "rules"


def cache_get(session_factory, user_id: uuid.UUID, text_sha256: str, engine: str, model_id: str) -> Optional[dict[str, Any]]:
    key = audit_cache_key(user_id, text_sha256, engine, model_id)
    with session_factory() as session:
        row = session.get(AuditCache, key)
        if row is None:
            return None
        return dict(row.snapshot)


def cache_put(session_factory, user_id: uuid.UUID, text_sha256: str, engine: str, model_id: str, snapshot: dict[str, Any]) -> None:
    key = audit_cache_key(user_id, text_sha256, engine, model_id)
    with session_factory() as session:
        row = session.get(AuditCache, key)
        if row is None:
            session.add(AuditCache(
                key_hash=key, user_id=user_id, text_sha256=text_sha256, engine=engine,
                ruleset_version=RULESET_VERSION, schema_version=SCHEMA_VERSION,
                model_id=model_id, snapshot=snapshot,
            ))
        else:
            row.snapshot = snapshot
        session.commit()


# --------------------------------------------------------------------------- #
# Gemini runtime toggle (persisted; env var provides the default)
# --------------------------------------------------------------------------- #


def env_gemini_enabled() -> bool:
    return os.getenv("GEMINI_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}


def gemini_enabled(session_factory) -> bool:
    """Effective Gemini state: the persisted toggle wins over the ``GEMINI_ENABLED`` env default."""
    with session_factory() as session:
        row = session.get(AppSetting, GEMINI_ENABLED_KEY)
        if row is not None:
            return row.value.strip().lower() not in {"0", "false", "no", "off"}
    return env_gemini_enabled()


def set_gemini_enabled(session_factory, enabled: bool) -> bool:
    with session_factory() as session:
        row = session.get(AppSetting, GEMINI_ENABLED_KEY)
        if row is None:
            session.add(AppSetting(key=GEMINI_ENABLED_KEY, value="true" if enabled else "false"))
        else:
            row.value = "true" if enabled else "false"
        session.commit()
    return gemini_enabled(session_factory)

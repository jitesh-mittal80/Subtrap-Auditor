"""PostgreSQL persistence for users, audit history and app settings.

SQLAlchemy 2.x ORM. Production reads ``DATABASE_URL`` (``postgresql+psycopg2://...``);
tests may inject a SQLite URL through ``create_app(db_url=...)`` — JSON columns use
``sa.JSON().with_variant(JSONB, "postgresql")`` and UUIDs use ``sa.Uuid`` so both
backends work from one model set. Reference DDL for fresh Postgres databases also lives
in ``scripts/migrations/001_init.sql``; ``Base.metadata.create_all`` provisions the same
schema for new databases automatically.
"""
import os
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

import sqlalchemy as sa
from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.pool import StaticPool

JSONCol = sa.JSON().with_variant(JSONB(), "postgresql")
AUDIT_STATUSES = ("running", "paused_for_approval", "completed", "error")
AUDIT_ENGINES = ("python", "llm")


class Base(DeclarativeBase):
    """Declarative base for all SubTrap tables."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class User(Base):
    """An authenticated account. Passwords are stored as bcrypt hashes only."""

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    username: Mapped[str] = mapped_column(String(80), nullable=False, unique=True, index=True)
    email: Mapped[str] = mapped_column(String(320), nullable=False, unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class AuditRun(Base):
    """One audit execution owned by a user; the full report snapshot is kept as JSON(B)."""

    __tablename__ = "audits"
    __table_args__ = (Index("ix_audits_user_created", "user_id", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    thread_id: Mapped[str] = mapped_column(String(36), nullable=False, unique=True, index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    engine: Mapped[str] = mapped_column(String(16), nullable=False, default="llm", index=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="running", index=True)
    friction_score: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    risk_grade: Mapped[Optional[str]] = mapped_column(String(2), nullable=True)
    model_used: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    from_cache: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    severity_breakdown: Mapped[dict[str, Any]] = mapped_column(JSONCol, nullable=False, default=dict)
    category_breakdown: Mapped[dict[str, Any]] = mapped_column(JSONCol, nullable=False, default=dict)
    snapshot: Mapped[Optional[dict[str, Any]]] = mapped_column(JSONCol, nullable=True)
    # full_input_text: the raw audit input text stored per run so history can restore it.
    # NULL for runs created before this column existed (backwards-compatible).
    full_input_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class AuditCache(Base):
    """Content-hash cache: identical (text, engine, ruleset, schema, model) inputs replay a stored report.

    The key is the SHA-256 of the composite ``user|text_sha256|engine|ruleset_version|
    schema_version|model_id`` string, so entries are user-scoped and never leak across accounts.
    """

    __tablename__ = "audit_cache"

    key_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    text_sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    engine: Mapped[str] = mapped_column(String(16), nullable=False)
    ruleset_version: Mapped[str] = mapped_column(String(64), nullable=False)
    schema_version: Mapped[str] = mapped_column(String(64), nullable=False)
    model_id: Mapped[str] = mapped_column(String(64), nullable=False)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONCol, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class AppSetting(Base):
    """Small key/value table for server-side runtime configuration (e.g. the Gemini toggle)."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


def default_database_url() -> str:
    return os.getenv("DATABASE_URL", "postgresql+psycopg://subtrap:subtrap@localhost:5432/subtrap")


def make_engine(url):
    """Create the SQLAlchemy engine.

    ``url`` may be a string or a ``sqlalchemy.engine.URL`` (tests quote paths via
    ``URL.create``). SQLite URLs use a shared static pool so background tasks and request
    handlers see the same in-file database.
    """
    url_text = url.render_as_string(hide_password=False) if isinstance(url, sa.engine.URL) else str(url)
    kwargs: dict[str, Any] = {"pool_pre_ping": True}
    if url_text.startswith("sqlite"):
        kwargs = {"connect_args": {"check_same_thread": False}, "poolclass": StaticPool}
    return sa.create_engine(url, **kwargs)


def make_session_factory(engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)

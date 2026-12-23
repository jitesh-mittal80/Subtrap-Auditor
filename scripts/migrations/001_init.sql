-- SubTrap Auditor - initial PostgreSQL schema (v2).
-- Equivalent DDL is also created automatically by SQLAlchemy's Base.metadata.create_all
-- for fresh databases; run this file manually when adopting an existing empty database
-- or when provisioning without application startup:
--   psql "$DATABASE_URL_WITHOUT_DRIVER" -f scripts/migrations/001_init.sql

BEGIN;

CREATE TABLE IF NOT EXISTS users (
    id            UUID PRIMARY KEY,
    username      VARCHAR(80)  NOT NULL,
    email         VARCHAR(320) NOT NULL,
    password_hash VARCHAR(255) NOT NULL,          -- bcrypt only; never plaintext
    created_at    TIMESTAMPTZ  NOT NULL,
    updated_at    TIMESTAMPTZ  NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ix_users_username ON users (username);
CREATE UNIQUE INDEX IF NOT EXISTS ix_users_email    ON users (email);

-- One row per audit execution; the full report snapshot (findings, traces, notices)
-- is persisted as JSONB so nested structures survive without dozens of tables.
CREATE TABLE IF NOT EXISTS audits (
    id                 SERIAL PRIMARY KEY,
    thread_id          VARCHAR(36)  NOT NULL,     -- LangGraph checkpoint thread id
    user_id            UUID         NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    title              VARCHAR(200) NOT NULL,
    status             VARCHAR(24)  NOT NULL,     -- running | paused_for_approval | completed | error
    friction_score     INTEGER,
    risk_grade         VARCHAR(2),
    model_used         VARCHAR(64),
    severity_breakdown JSONB        NOT NULL DEFAULT '{}'::jsonb,
    category_breakdown JSONB        NOT NULL DEFAULT '{}'::jsonb,
    snapshot           JSONB,                     -- full AuditSnapshot incl. nested findings
    created_at         TIMESTAMPTZ  NOT NULL,
    updated_at         TIMESTAMPTZ  NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ix_audits_thread_id ON audits (thread_id);
CREATE INDEX IF NOT EXISTS ix_audits_user_id          ON audits (user_id);
CREATE INDEX IF NOT EXISTS ix_audits_user_created     ON audits (user_id, created_at);
CREATE INDEX IF NOT EXISTS ix_audits_status           ON audits (status);

-- Runtime server settings (currently: the Gemini enable/disable toggle).
CREATE TABLE IF NOT EXISTS app_settings (
    key        VARCHAR(64) PRIMARY KEY,
    value      TEXT        NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);

COMMIT;

-- SubTrap Auditor - engine selector + content-hash cache (v2.1).
-- Fresh databases can also rely on SQLAlchemy's Base.metadata.create_all; run this
-- against an existing database provisioned with 001_init.sql:
--   psql "$DATABASE_URL_WITHOUT_DRIVER" -f scripts/migrations/002_engine_and_cache.sql

BEGIN;

ALTER TABLE audits ADD COLUMN IF NOT EXISTS engine     VARCHAR(16) NOT NULL DEFAULT 'llm';
ALTER TABLE audits ADD COLUMN IF NOT EXISTS from_cache BOOLEAN     NOT NULL DEFAULT FALSE;
CREATE INDEX IF NOT EXISTS ix_audits_engine ON audits (engine);

-- Deterministic replay store: one row per
-- (user, canonical-text sha256, engine, ruleset_version, schema_version, model_id).
CREATE TABLE IF NOT EXISTS audit_cache (
    key_hash        CHAR(64) PRIMARY KEY,          -- sha256 of the composite cache key
    user_id         UUID        NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    text_sha256     CHAR(64)    NOT NULL,
    engine          VARCHAR(16) NOT NULL,
    ruleset_version VARCHAR(64) NOT NULL,
    schema_version  VARCHAR(64) NOT NULL,
    model_id        VARCHAR(64) NOT NULL,
    snapshot        JSONB       NOT NULL,          -- pre-approval report snapshot
    created_at      TIMESTAMPTZ NOT NULL,
    updated_at      TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_audit_cache_user      ON audit_cache (user_id);
CREATE INDEX IF NOT EXISTS ix_audit_cache_text      ON audit_cache (text_sha256);

COMMIT;

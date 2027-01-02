-- SubTrap Auditor - full_input_text column + cache-invalidating ruleset version bump (v2.2).
--
-- Adds the ``full_input_text`` column to ``audits`` so every audit run stores
-- the raw policy text submitted by the user.  The column is intentionally
-- nullable: existing rows keep NULL (backwards-compatible), and the frontend
-- falls back gracefully ("input text not available for this older audit") when
-- the value is missing.
--
-- The cache-key versions RULESET_VERSION / SCHEMA_VERSION are bumped in
-- src/state.py; the application invalidates stale cache entries automatically
-- at runtime because the composite key hash changes.  No DDL change is needed
-- for the audit_cache table itself.
--
-- Apply against a running PostgreSQL database:
--   psql "$DATABASE_URL_WITHOUT_DRIVER" -f scripts/migrations/003_full_input_text.sql

BEGIN;

ALTER TABLE audits ADD COLUMN IF NOT EXISTS full_input_text TEXT;

COMMIT;

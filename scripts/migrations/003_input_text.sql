-- SubTrap Auditor - persist the full audit input text per run (v2.2).
-- Fresh databases also get this column from SQLAlchemy's metadata.create_all.
-- Apply against an existing database provisioned with 001/002:
--   psql "$DATABASE_URL_WITHOUT_DRIVER" -f scripts/migrations/003_input_text.sql

BEGIN;

ALTER TABLE audits ADD COLUMN IF NOT EXISTS input_text TEXT;  -- full raw input, keyed by thread_id

COMMIT;

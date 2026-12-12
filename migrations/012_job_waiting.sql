-- Phase 7: make waiting jobs that no worker will run visible, and let an operator end them.
-- A worker that refuses a waiting job (requested for other versions, or a question created before
-- versions were recorded) records why here; the API shows it. Cleared when a worker claims the job.
-- Existing rows are unchanged (the new columns start NULL).
ALTER TABLE investigation_jobs ADD COLUMN waiting_reason TEXT
    CHECK (waiting_reason IN ('VERSION_MISMATCH', 'LEGACY_UNVERSIONED'));
ALTER TABLE investigation_jobs ADD COLUMN waiting_detail JSONB;
ALTER TABLE investigation_jobs ADD COLUMN waiting_since TIMESTAMPTZ;

-- Phase 7: investigation and question job backpressure.
-- The API admits a new job only while the merchant's and the shared queue's unfinished jobs
-- (status queued or running) are below their limits; it counts them under a transaction-scoped
-- advisory lock (investigation/jobs.py). This partial index keeps those counts cheap however many
-- finished jobs accumulate. No existing row is changed.
CREATE INDEX investigation_jobs_unfinished ON investigation_jobs (merchant_id)
    WHERE status IN ('queued', 'running');

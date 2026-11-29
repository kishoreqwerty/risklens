-- Versions a job was requested for (agent, prompt, tool schema), recorded by the API at creation.
-- Workers only claim jobs whose requested versions match their own, so a stale worker image cannot
-- silently run a job intended for another version. Existing jobs keep NULL (not backfilled); for
-- them the investigation idempotency key, which embeds agent and prompt versions, is used instead.
ALTER TABLE investigation_jobs ADD COLUMN requested_versions JSONB;

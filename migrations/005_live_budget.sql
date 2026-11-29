-- Phase 4: atomic live-provider token budget (reserve before each request, settle after).
-- A single locked row serializes reservations across concurrent jobs and workers.
CREATE TABLE live_token_budget (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    reserved_tokens BIGINT NOT NULL DEFAULT 0 CHECK (reserved_tokens >= 0),
    charged_tokens BIGINT NOT NULL DEFAULT 0 CHECK (charged_tokens >= 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
INSERT INTO live_token_budget (id) VALUES (1);

-- Per-call accounting. For live calls: reserved_tokens is the upper bound held before the
-- request; charged_tokens is what was counted against the budget after it (actual usage,
-- or the full reservation when the outcome is ambiguous). settled = false means the worker
-- stopped before settling; such reservations stay counted (conservative).
ALTER TABLE provider_calls
    ADD COLUMN reserved_tokens INTEGER,
    ADD COLUMN charged_tokens INTEGER,
    ADD COLUMN reasoning_tokens INTEGER,
    ADD COLUMN settled BOOLEAN NOT NULL DEFAULT TRUE;

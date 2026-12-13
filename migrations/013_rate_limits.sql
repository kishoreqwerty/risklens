-- Phase 7: per-merchant API rate limiting, shared by every API process and worker.
-- One row per merchant and fixed window. The API increments it with a single atomic
-- INSERT ... ON CONFLICT DO UPDATE, so concurrent requests cannot over-admit, and it deletes the
-- merchant's older windows when a new window starts. The window length is part of the key, so
-- changing RATE_LIMIT_WINDOW_SECONDS never mixes counts. No other table is touched.
CREATE TABLE api_rate_limits (
    merchant_id    TEXT    NOT NULL,
    window_seconds INTEGER NOT NULL CHECK (window_seconds > 0),
    window_start   BIGINT  NOT NULL,  -- Unix seconds, a multiple of window_seconds
    requests       INTEGER NOT NULL CHECK (requests > 0),
    PRIMARY KEY (merchant_id, window_seconds, window_start)
);

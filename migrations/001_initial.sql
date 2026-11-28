CREATE TABLE transactions (
    id UUID PRIMARY KEY,
    merchant_id TEXT NOT NULL,
    external_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    request JSONB NOT NULL,
    decision JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (merchant_id, idempotency_key),
    UNIQUE (merchant_id, external_id)
);
CREATE INDEX transactions_merchant_created ON transactions (merchant_id, created_at DESC, id DESC);
CREATE TABLE audit_records (
    id BIGSERIAL PRIMARY KEY,
    merchant_id TEXT NOT NULL,
    transaction_id UUID NOT NULL REFERENCES transactions(id),
    event_type TEXT NOT NULL,
    payload JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE outbox_events (
    id UUID PRIMARY KEY,
    merchant_id TEXT NOT NULL,
    transaction_id UUID NOT NULL REFERENCES transactions(id),
    event_type TEXT NOT NULL,
    schema_version INTEGER NOT NULL,
    payload JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    published_at TIMESTAMPTZ
);
CREATE INDEX outbox_pending ON outbox_events (created_at, id) WHERE published_at IS NULL;

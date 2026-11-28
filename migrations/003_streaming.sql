-- Phase 3: outbox publishing bookkeeping, review cases, idempotent consumers, feature comparisons.
-- Existing transactions, decisions, audit records and outbox payloads are not modified.

-- Publisher bookkeeping. published_at stays NULL until Kafka acknowledges the event.
ALTER TABLE outbox_events
    ADD COLUMN publish_attempts INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN last_publish_error TEXT,
    ADD COLUMN kafka_partition INTEGER,
    ADD COLUMN kafka_offset BIGINT;
CREATE INDEX outbox_events_transaction ON outbox_events (transaction_id);

-- Lets child tables reference (merchant_id, transaction id) so a row can never point at
-- another merchant's transaction.
ALTER TABLE transactions ADD CONSTRAINT transactions_merchant_transaction UNIQUE (merchant_id, id);

-- One durable case per qualifying transaction. Three separate concepts:
--   decision          what the decision engine returned (review or block), copied from the stored decision
--   simulated_action  the simulated effect of that decision (no real payment action exists)
--   analyst_*         the human disposition, NULL until an analyst records one (Phase 5)
CREATE TABLE review_cases (
    id UUID PRIMARY KEY,
    merchant_id TEXT NOT NULL,
    transaction_id UUID NOT NULL,
    account_id TEXT NOT NULL,
    source_event_id UUID,
    source_event_schema_version INTEGER,
    created_by TEXT NOT NULL CHECK (created_by IN ('case_consumer', 'reconciliation')),
    decision TEXT NOT NULL CHECK (decision IN ('review', 'block')),
    simulated_action TEXT NOT NULL CHECK (simulated_action IN ('none', 'simulated_block')),
    reason_codes JSONB NOT NULL,
    rules_version TEXT NOT NULL,
    rules_digest TEXT NOT NULL,
    model_assessment JSONB,
    decision_created_at TIMESTAMPTZ NOT NULL,
    case_status TEXT NOT NULL DEFAULT 'open' CHECK (case_status IN ('open', 'in_review', 'closed')),
    analyst_disposition TEXT CHECK (analyst_disposition IN ('confirmed_fraud', 'legitimate', 'inconclusive')),
    disposition_by TEXT,
    disposition_at TIMESTAMPTZ,
    version INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (merchant_id, transaction_id),
    FOREIGN KEY (merchant_id, transaction_id) REFERENCES transactions (merchant_id, id),
    CHECK ((decision = 'block') = (simulated_action = 'simulated_block')),
    CHECK ((analyst_disposition IS NULL) = (disposition_at IS NULL))
);
CREATE INDEX review_cases_merchant_open ON review_cases (merchant_id, case_status, created_at DESC);

-- Per-consumer deduplication ledger keyed by event_id (at-least-once delivery).
CREATE TABLE consumer_processed_events (
    consumer TEXT NOT NULL,
    event_id UUID NOT NULL,
    merchant_id TEXT NOT NULL,
    transaction_id UUID NOT NULL,
    outcome TEXT NOT NULL,
    kafka_partition INTEGER,
    kafka_offset BIGINT,
    processed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (consumer, event_id)
);

-- Messages a consumer could not process permanently (for example malformed or a merchant
-- mismatch). Their offsets are committed so they cannot block the partition.
CREATE TABLE consumer_dead_letters (
    id BIGSERIAL PRIMARY KEY,
    consumer TEXT NOT NULL,
    topic TEXT NOT NULL,
    kafka_partition INTEGER NOT NULL,
    kafka_offset BIGINT NOT NULL,
    error TEXT NOT NULL,
    raw_value TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (consumer, topic, kafka_partition, kafka_offset)
);

-- Redis feature shadow comparison against the PostgreSQL features used for the decision.
CREATE TABLE feature_comparisons (
    transaction_id UUID PRIMARY KEY,
    merchant_id TEXT NOT NULL,
    event_id UUID NOT NULL,
    request_time_status TEXT,
    request_time_max_abs_diff DOUBLE PRECISION,
    consume_time_status TEXT NOT NULL,
    consume_time_max_abs_diff DOUBLE PRECISION,
    compared_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (merchant_id, transaction_id) REFERENCES transactions (merchant_id, id)
);

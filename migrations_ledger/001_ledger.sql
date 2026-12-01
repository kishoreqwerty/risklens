-- Live-call token ledger (Phase 6). Paid-call accounting lives in its own database
-- (risklens_ledger), separate from the job database that test fixtures clean up.
-- Test ledgers (purpose = 'test') use the same schema in the test database.
--
-- Protections enforced here, not only by convention:
-- * charged_tokens never decreases; ledger rows and settled calls are never deleted;
-- * historical adjustments are append-only and can only add charges (never free budget).

CREATE TABLE ledger_accounts (
    ledger_id TEXT PRIMARY KEY CHECK (length(ledger_id) BETWEEN 1 AND 100),
    purpose TEXT NOT NULL CHECK (purpose IN ('live', 'test')),
    reserved_tokens BIGINT NOT NULL DEFAULT 0 CHECK (reserved_tokens >= 0),
    charged_tokens BIGINT NOT NULL DEFAULT 0 CHECK (charged_tokens >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One row per live provider request: the upper bound reserved before it, the charge after it.
CREATE TABLE ledger_calls (
    id BIGSERIAL PRIMARY KEY,
    ledger_id TEXT NOT NULL REFERENCES ledger_accounts (ledger_id),
    source_database TEXT NOT NULL,      -- database holding the job (jobs live elsewhere; no FK)
    job_id UUID NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    outcome TEXT NOT NULL,
    reserved_tokens INTEGER NOT NULL CHECK (reserved_tokens >= 0),
    charged_tokens INTEGER CHECK (charged_tokens >= 0),
    input_tokens INTEGER,
    output_tokens INTEGER,
    reasoning_tokens INTEGER,
    request_id TEXT,
    latency_ms DOUBLE PRECISION,
    settled BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    settled_at TIMESTAMPTZ,
    CHECK (settled = (charged_tokens IS NOT NULL AND settled_at IS NOT NULL))
);
CREATE INDEX ledger_calls_unsettled ON ledger_calls (ledger_id, created_at) WHERE NOT settled;

-- Explicit, documented aggregate charges that have no per-call rows here, e.g. spending
-- recorded before this ledger existed. They add to charged_tokens and are never reversed.
CREATE TABLE ledger_adjustments (
    id BIGSERIAL PRIMARY KEY,
    ledger_id TEXT NOT NULL REFERENCES ledger_accounts (ledger_id),
    kind TEXT NOT NULL CHECK (kind IN ('historical_carryover')),
    tokens BIGINT NOT NULL CHECK (tokens >= 0),
    source TEXT NOT NULL,
    note TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (ledger_id, kind, source)
);

CREATE FUNCTION ledger_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    ledger_purpose TEXT;
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF TG_TABLE_NAME = 'ledger_accounts' THEN
            ledger_purpose := OLD.purpose;
        ELSE
            SELECT purpose INTO ledger_purpose FROM ledger_accounts WHERE ledger_id = OLD.ledger_id;
        END IF;
        IF ledger_purpose = 'test' THEN
            RETURN OLD;  -- a test may remove its own test ledger
        END IF;
        RAISE EXCEPTION 'ledger: % rows of a live ledger cannot be deleted', TG_TABLE_NAME;
    END IF;
    IF TG_TABLE_NAME = 'ledger_accounts' THEN
        IF NEW.charged_tokens < OLD.charged_tokens THEN
            RAISE EXCEPTION 'ledger: charged_tokens cannot decrease (% -> %)', OLD.charged_tokens, NEW.charged_tokens;
        END IF;
        IF NEW.purpose <> OLD.purpose OR NEW.ledger_id <> OLD.ledger_id THEN
            RAISE EXCEPTION 'ledger: ledger_id and purpose are immutable';
        END IF;
    ELSIF TG_TABLE_NAME = 'ledger_calls' AND OLD.settled THEN
        RAISE EXCEPTION 'ledger: settled calls are immutable';
    ELSIF TG_TABLE_NAME = 'ledger_adjustments' THEN
        RAISE EXCEPTION 'ledger: adjustments are append-only';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER ledger_accounts_guard BEFORE UPDATE OR DELETE ON ledger_accounts
    FOR EACH ROW EXECUTE FUNCTION ledger_guard();
CREATE TRIGGER ledger_calls_guard BEFORE UPDATE OR DELETE ON ledger_calls
    FOR EACH ROW EXECUTE FUNCTION ledger_guard();
CREATE TRIGGER ledger_adjustments_guard BEFORE UPDATE OR DELETE ON ledger_adjustments
    FOR EACH ROW EXECUTE FUNCTION ledger_guard();
-- TRUNCATE bypasses row triggers; refuse it outright.
CREATE FUNCTION ledger_no_truncate() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'ledger: TRUNCATE is not allowed on %', TG_TABLE_NAME;
END $$;
CREATE TRIGGER ledger_accounts_no_truncate BEFORE TRUNCATE ON ledger_accounts
    FOR EACH STATEMENT EXECUTE FUNCTION ledger_no_truncate();
CREATE TRIGGER ledger_calls_no_truncate BEFORE TRUNCATE ON ledger_calls
    FOR EACH STATEMENT EXECUTE FUNCTION ledger_no_truncate();
CREATE TRIGGER ledger_adjustments_no_truncate BEFORE TRUNCATE ON ledger_adjustments
    FOR EACH STATEMENT EXECUTE FUNCTION ledger_no_truncate();

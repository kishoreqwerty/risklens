-- Phase 4: retrieval (pgvector) and investigation jobs. Existing rows are not modified.
CREATE EXTENSION IF NOT EXISTS vector;

-- Playbook documents. A (doc_id, version) pair is immutable: changed content needs a new version.
CREATE TABLE rag_documents (
    doc_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version > 0),
    title TEXT NOT NULL,
    source TEXT NOT NULL,
    license TEXT NOT NULL,
    synthetic BOOLEAN NOT NULL,
    content_sha256 TEXT NOT NULL,
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (doc_id, version)
);

CREATE TABLE rag_chunks (
    chunk_id TEXT PRIMARY KEY,  -- {doc_id}@v{version}#{chunker_version}:{ordinal}
    doc_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    chunker_version TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    heading TEXT NOT NULL,
    text TEXT NOT NULL,
    text_sha256 TEXT NOT NULL,
    FOREIGN KEY (doc_id, version) REFERENCES rag_documents (doc_id, version),
    UNIQUE (doc_id, version, chunker_version, ordinal)
);

-- One index per (embedding provider, model, dimensions, chunker). Embeddings of different
-- indexes are never compared: queries always filter on index_id, and the dimension check
-- below rejects vectors that do not match their index.
CREATE TABLE rag_indexes (
    index_id TEXT PRIMARY KEY,
    embedding_provider TEXT NOT NULL,
    embedding_model TEXT NOT NULL,
    dimensions INTEGER NOT NULL CHECK (dimensions > 0 AND dimensions <= 4000),
    chunker_version TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (index_id, dimensions)
);

CREATE TABLE rag_embeddings (
    index_id TEXT NOT NULL,
    chunk_id TEXT NOT NULL REFERENCES rag_chunks (chunk_id),
    dimensions INTEGER NOT NULL,
    embedding vector NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (index_id, chunk_id),
    FOREIGN KEY (index_id, dimensions) REFERENCES rag_indexes (index_id, dimensions),
    CHECK (vector_dims(embedding) = dimensions)
);

-- Lets jobs reference (merchant_id, case id) so a job can never point at another merchant's case.
ALTER TABLE review_cases ADD CONSTRAINT review_cases_merchant_case UNIQUE (merchant_id, id);

CREATE TABLE investigation_jobs (
    id UUID PRIMARY KEY,
    merchant_id TEXT NOT NULL,
    case_id UUID NOT NULL,
    transaction_id UUID NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('investigation', 'question')),
    dedup_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    question JSONB,
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'completed', 'incomplete', 'failed')),
    status_reason TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    lease_owner TEXT,
    lease_expires_at TIMESTAMPTZ,
    versions JSONB NOT NULL DEFAULT '{}'::jsonb,
    result JSONB,
    usage JSONB NOT NULL DEFAULT '{}'::jsonb,
    actions JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (merchant_id, dedup_key),
    FOREIGN KEY (merchant_id, case_id) REFERENCES review_cases (merchant_id, id),
    FOREIGN KEY (merchant_id, transaction_id) REFERENCES transactions (merchant_id, id),
    CHECK ((status IN ('completed', 'incomplete', 'failed')) = (finished_at IS NOT NULL))
);
CREATE INDEX investigation_jobs_claim ON investigation_jobs (created_at) WHERE status IN ('queued', 'running');
CREATE INDEX investigation_jobs_case ON investigation_jobs (merchant_id, case_id, created_at DESC);

-- Every provider call, for token/cost accounting and the live-call budget.
CREATE TABLE provider_calls (
    id BIGSERIAL PRIMARY KEY,
    job_id UUID NOT NULL REFERENCES investigation_jobs (id),
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    live BOOLEAN NOT NULL,
    outcome TEXT NOT NULL,
    request_id TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    latency_ms DOUBLE PRECISION NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX provider_calls_live ON provider_calls (created_at) WHERE live;

-- Phase 7: individual analyst identity (OpenID Connect) with per-merchant roles.
-- Merchant API keys remain service credentials for ingestion and automation; they are not
-- analyst identities. Earlier audit records keep their merchant-key attribution unchanged.

-- Who may act for which merchant. Identity = (issuer, verified email); role is per merchant.
CREATE TABLE analyst_memberships (
    issuer TEXT NOT NULL,
    email TEXT NOT NULL CHECK (email = lower(email) AND position('@' IN email) > 1),
    merchant_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('viewer', 'analyst')),
    granted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    granted_by TEXT NOT NULL,
    PRIMARY KEY (issuer, email, merchant_id)
);

-- Append-only history of grants, role changes and revocations.
CREATE TABLE analyst_membership_events (
    id BIGSERIAL PRIMARY KEY,
    issuer TEXT NOT NULL,
    email TEXT NOT NULL,
    merchant_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('grant', 'revoke')),
    role TEXT CHECK (role IN ('viewer', 'analyst')),
    actor TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Server-side sessions. Only a SHA-256 of the session token is stored; the token itself lives in an
-- HttpOnly cookie. Sessions end at expires_at (absolute), after the idle limit since last_seen_at,
-- or when revoked (logout).
CREATE TABLE analyst_sessions (
    token_sha256 TEXT PRIMARY KEY,
    issuer TEXT NOT NULL,
    subject TEXT NOT NULL,
    email TEXT NOT NULL,
    name TEXT,
    csrf_token TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    revoked_at TIMESTAMPTZ,
    revoke_reason TEXT
);
CREATE INDEX analyst_sessions_identity ON analyst_sessions (issuer, subject);

-- Pending sign-ins: OIDC state, nonce and PKCE verifier (single use, short-lived).
CREATE TABLE auth_requests (
    state_sha256 TEXT PRIMARY KEY,
    nonce TEXT NOT NULL,
    code_verifier TEXT NOT NULL,
    return_to TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

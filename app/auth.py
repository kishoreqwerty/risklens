"""Who is calling and what they may do (Phase 7).

Two kinds of principals:
- **service**: a merchant API key (`X-API-Key`). For ingestion and merchant automation. It is not a
  person; it can never record a disposition.
- **analyst**: an individual signed in through OpenID Connect (app/oidc.py), identified by
  (issuer, subject, verified email), holding a server-side session (HttpOnly cookie). Each analyst has
  a role per merchant (`viewer` or `analyst`) in `analyst_memberships`; the merchant for a request is
  chosen with the `X-RiskLens-Merchant` header (optional when the analyst has exactly one membership).

Permission matrix (PERMISSIONS):

| Permission            | service key | viewer | analyst |
|-----------------------|-------------|--------|---------|
| transactions:submit   | yes         | no     | no      |
| transactions:read     | yes         | no     | no      |
| data:read             | yes         | yes    | yes     |  overview, summaries, cases, evidence, history, jobs
| jobs:start            | yes         | no     | yes     |  investigations and case questions
| cases:dispose         | no          | no     | yes     |  confirm fraud, false positive, escalate, close

A request may not carry both a session cookie and an API key. Unsafe methods from analysts need the
session's CSRF token in `X-CSRF-Token`.
"""

import hashlib
import hmac
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, Request

PERMISSIONS: dict[str, frozenset[str]] = {
    "transactions:submit": frozenset({"service"}),
    "transactions:read": frozenset({"service"}),
    "data:read": frozenset({"service", "viewer", "analyst"}),
    "jobs:start": frozenset({"service", "analyst"}),
    "cases:dispose": frozenset({"analyst"}),
}
ROLES = ("viewer", "analyst")
MERCHANT_HEADER = "X-RiskLens-Merchant"
CSRF_HEADER = "X-CSRF-Token"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass(frozen=True)
class Principal:
    kind: str  # "service" or "analyst"
    merchant_id: str
    role: str  # "service", "viewer" or "analyst"
    issuer: str | None = None
    subject: str | None = None
    email: str | None = None
    name: str | None = None
    memberships: tuple = field(default_factory=tuple)

    def actor(self) -> dict:
        """Who did it, for audit records and feedback events."""
        if self.kind == "service":
            return {"type": "merchant_api_key", "merchant_id": self.merchant_id, "individual_identity": None,
                    "note": "merchant API key (service credential); no individual analyst identity"}
        return {"type": "analyst", "merchant_id": self.merchant_id, "role": self.role, "issuer": self.issuer,
                "subject": self.subject, "email": self.email, "individual_identity": self.email}

    def label(self) -> str:
        return f"merchant:{self.merchant_id}" if self.kind == "service" else f"analyst:{self.email}"


# ---- Sessions ---------------------------------------------------------------------------------

def create_session(connection, settings, *, issuer: str, subject: str, email: str, name: str | None) -> tuple[str, dict]:
    """Returns (cookie token, session row). Only the token's SHA-256 is stored."""
    token = secrets.token_urlsafe(32)
    row = connection.execute(
        "INSERT INTO analyst_sessions (token_sha256, issuer, subject, email, name, csrf_token, expires_at) "
        "VALUES (%s,%s,%s,%s,%s,%s, now() + make_interval(hours => %s)) RETURNING *",
        (token_hash(token), issuer, subject, email.lower(), name, secrets.token_urlsafe(24),
         settings.session_absolute_hours)).fetchone()
    return token, row


def load_session(connection, settings, token: str) -> dict | None:
    """The live session for this token, touching last_seen_at; None if unknown, revoked or expired."""
    row = connection.execute(
        "UPDATE analyst_sessions SET last_seen_at = now() WHERE token_sha256=%s AND revoked_at IS NULL "
        "AND expires_at > now() AND last_seen_at > now() - make_interval(mins => %s) RETURNING *",
        (token_hash(token), settings.session_idle_minutes)).fetchone()
    return row


def revoke_session(connection, token: str, reason: str) -> bool:
    return connection.execute(
        "UPDATE analyst_sessions SET revoked_at = now(), revoke_reason=%s WHERE token_sha256=%s "
        "AND revoked_at IS NULL RETURNING token_sha256", (reason, token_hash(token))).fetchone() is not None


def memberships(connection, issuer: str, email: str) -> list[dict]:
    return [dict(r) for r in connection.execute(
        "SELECT merchant_id, role FROM analyst_memberships WHERE issuer=%s AND email=%s ORDER BY merchant_id",
        (issuer, email.lower())).fetchall()]


def grant(connection, *, issuer: str, email: str, merchant_id: str, role: str, actor: str) -> None:
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}")
    with connection.transaction():
        connection.execute(
            "INSERT INTO analyst_memberships (issuer, email, merchant_id, role, granted_by) VALUES (%s,%s,%s,%s,%s) "
            "ON CONFLICT (issuer, email, merchant_id) DO UPDATE SET role=EXCLUDED.role, granted_at=now(), "
            "granted_by=EXCLUDED.granted_by", (issuer, email.lower(), merchant_id, role, actor))
        connection.execute(
            "INSERT INTO analyst_membership_events (issuer, email, merchant_id, action, role, actor) "
            "VALUES (%s,%s,%s,'grant',%s,%s)", (issuer, email.lower(), merchant_id, role, actor))


def revoke(connection, *, issuer: str, email: str, merchant_id: str, actor: str) -> bool:
    with connection.transaction():
        removed = connection.execute(
            "DELETE FROM analyst_memberships WHERE issuer=%s AND email=%s AND merchant_id=%s RETURNING role",
            (issuer, email.lower(), merchant_id)).fetchone()
        if removed:
            connection.execute(
                "INSERT INTO analyst_membership_events (issuer, email, merchant_id, action, role, actor) "
                "VALUES (%s,%s,%s,'revoke',%s,%s)", (issuer, email.lower(), merchant_id, removed["role"], actor))
    return removed is not None


# ---- Request authentication ----------------------------------------------------------------------

def authenticate(request: Request, settings, connect) -> tuple[Principal | None, dict | None]:
    """(principal, session row). Raises 401/400/403 for bad credentials or merchant selection."""
    token = request.cookies.get(settings.session_cookie_name)
    api_key = request.headers.get("X-API-Key")
    if token and api_key:
        raise HTTPException(400, "Use either a session or an API key, not both")
    if api_key:
        for merchant_id, expected in settings.merchant_api_keys.items():
            if hmac.compare_digest(api_key.encode(), expected.encode()):
                return Principal("service", merchant_id, "service"), None
        raise HTTPException(401, "Invalid API key")
    if not token:
        raise HTTPException(401, {"code": "NOT_SIGNED_IN", "message": "Sign in required"})
    with connect() as connection:
        session = load_session(connection, settings, token)
        if session is None:
            raise HTTPException(401, {"code": "SESSION_EXPIRED", "message": "Session expired or signed out"})
        member_of = memberships(connection, session["issuer"], session["email"])
        connection.commit()
    roles = {m["merchant_id"]: m["role"] for m in member_of}
    wanted = request.headers.get(MERCHANT_HEADER)
    if wanted is None:
        if len(roles) != 1:
            raise HTTPException(400, {"code": "MERCHANT_REQUIRED", "message": f"Choose a merchant with {MERCHANT_HEADER}"})
        wanted = next(iter(roles))
    if wanted not in roles:
        raise HTTPException(403, {"code": "NOT_A_MEMBER", "message": "You have no access to this merchant"})
    return Principal("analyst", wanted, roles[wanted], session["issuer"], session["subject"], session["email"],
                     session["name"], tuple(member_of)), session


def require(permission: str, settings, connect):
    """FastAPI dependency: authenticate, check the permission for the principal's role, enforce CSRF."""
    allowed = PERMISSIONS[permission]

    def dependency(request: Request) -> Principal:
        principal, session = authenticate(request, settings, connect)
        if principal.role not in allowed:
            raise HTTPException(403, {"code": "FORBIDDEN", "message": f"{principal.role} may not {permission}"})
        if session is not None and request.method not in SAFE_METHODS:
            sent = request.headers.get(CSRF_HEADER, "")
            if not hmac.compare_digest(sent.encode(), session["csrf_token"].encode()):
                raise HTTPException(403, {"code": "CSRF", "message": "Missing or invalid CSRF token"})
        return principal

    return dependency


def session_expiry(session: dict, settings) -> dict:
    idle_until = session["last_seen_at"] + timedelta(minutes=settings.session_idle_minutes)
    return {"expires_at": session["expires_at"], "idle_expires_at": min(idle_until, session["expires_at"]),
            "now": datetime.now(UTC)}

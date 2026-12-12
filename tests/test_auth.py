"""Analyst authentication and authorization (Phase 7) against a fake OpenID Connect provider.

The provider is simulated in-process (httpx MockTransport) with real RS256-signed ID tokens, so the
API's discovery, PKCE, token exchange and ID-token validation run for real. Sessions, memberships and
permissions use real PostgreSQL."""

import base64
import hashlib
import os
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from joserfc import jwt
from joserfc.jwk import KeySet, RSAKey
from psycopg.rows import dict_row

from app import auth
from app.database import migrate
from app.main import create_app
from app.settings import Settings
from streaming.cases import reconcile

ISSUER = "https://idp.risklens.test"
CLIENT_ID = "risklens-dashboard"
REDIRECT = "http://127.0.0.1:5173/api/auth/callback"


class FakeProvider:
    """Discovery, keys and a token endpoint that checks PKCE; ID tokens are signed per sign-in."""

    def __init__(self):
        self.key = RSAKey.generate_key(2048, parameters={"kid": "k1"})
        self.other_key = RSAKey.generate_key(2048, parameters={"kid": "k1"})
        self.codes: dict[str, dict] = {}
        self.overrides: dict = {}
        self.sign_with = self.key

    def authorize(self, url: str, email: str, sub: str, verified=True) -> str:
        """What the browser would do at the provider: returns the code for the callback."""
        query = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        assert query["code_challenge_method"] == "S256" and query["client_id"] == CLIENT_ID
        code = uuid4().hex
        self.codes[code] = {"challenge": query["code_challenge"], "nonce": query["nonce"], "email": email,
                            "sub": sub, "verified": verified}
        return code, query["state"]

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/.well-known/openid-configuration"):
            return httpx.Response(200, json={"issuer": ISSUER, "authorization_endpoint": f"{ISSUER}/auth",
                                             "token_endpoint": f"{ISSUER}/token", "jwks_uri": f"{ISSUER}/keys"})
        if request.url.path.endswith("/keys"):
            return httpx.Response(200, json=KeySet([self.key]).as_dict(private=False))
        if request.url.path.endswith("/token"):
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            grant = self.codes.pop(form.get("code"), None)
            verifier = form.get("code_verifier", "")
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            if grant is None or challenge != grant["challenge"]:
                return httpx.Response(400, json={"error": "invalid_grant"})
            now = int(time.time())
            claims = {"iss": ISSUER, "aud": CLIENT_ID, "sub": grant["sub"], "email": grant["email"],
                      "email_verified": grant["verified"], "nonce": grant["nonce"], "iat": now, "exp": now + 300,
                      "name": "Test Analyst", **self.overrides}
            token = jwt.encode({"alg": "RS256", "kid": "k1"}, claims, self.sign_with)
            return httpx.Response(200, json={"id_token": token, "access_token": "unused", "token_type": "Bearer"})
        return httpx.Response(404)


@pytest.fixture
def stack():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to run PostgreSQL integration tests")
    suffix = uuid4().hex[:8]
    merchants = [f"auth-a-{suffix}", f"auth-b-{suffix}"]
    keys = {m: uuid4().hex for m in merchants}
    settings = Settings(database_url=url, merchant_api_keys=keys, oidc_issuer=ISSUER, oidc_client_id=CLIENT_ID,
                        oidc_client_secret="client-secret-for-tests-only", oidc_redirect_uri=REDIRECT,
                        oidc_internal_url=None, _env_file=None)
    migrate(settings)
    db = psycopg.connect(url, autocommit=True, row_factory=dict_row)
    provider = FakeProvider()
    app = create_app(settings)
    app.state.set_oidc_http(httpx.Client(transport=httpx.MockTransport(provider.handler)))
    client = TestClient(app, follow_redirects=False)
    client.__enter__()
    emails = []

    def member(email, tenant=0, role="analyst"):
        auth.grant(db, issuer=ISSUER, email=email, merchant_id=merchants[tenant], role=role, actor="test")
        emails.append(email.lower())

    def sign_in(email, role="analyst", tenant=0, grant=True, verified=True, return_to="/cases"):
        if grant:
            member(email, tenant, role)
        emails.append(email.lower())
        login = client.get("/auth/login", params={"return_to": return_to})
        assert login.status_code == 302
        code, state = provider.authorize(login.headers["location"], email, f"sub-{email}", verified)
        callback = client.get("/auth/callback", params={"code": code, "state": state})
        client.cookies.clear()  # sessions are sent explicitly per request in these tests
        return callback

    def session_headers(callback, tenant=0):
        token = callback.cookies[settings.session_cookie_name]
        who = client.get("/v1/whoami", headers={"Cookie": f"{settings.session_cookie_name}={token}"}).json()
        return {"Cookie": f"{settings.session_cookie_name}={token}", "X-CSRF-Token": who["csrf_token"],
                "X-RiskLens-Merchant": merchants[tenant]}

    def case(tenant=0):
        body = {"external_id": uuid4().hex, "account_id": "acct-1", "amount_minor": 100000, "currency": "USD",
                "merchant_category": "retail", "occurred_at": datetime.now(UTC).isoformat()}
        decided = client.post("/v1/transactions", json=body, headers={"X-API-Key": keys[merchants[tenant]],
                                                                      "Idempotency-Key": uuid4().hex}).json()
        reconcile(db, merchants[tenant])
        return str(db.execute("SELECT id FROM review_cases WHERE transaction_id=%s",
                              (decided["transaction_id"],)).fetchone()["id"])

    yield SimpleNamespace(client=client, db=db, settings=settings, provider=provider, merchants=merchants, keys=keys,
                          sign_in=sign_in, session_headers=session_headers, case=case, member=member, suffix=suffix)
    client.__exit__(None, None, None)
    for email in set(emails):
        for table in ("analyst_sessions", "analyst_memberships", "analyst_membership_events"):
            db.execute(f"DELETE FROM {table} WHERE email=%s", (email,))
    for table in ("investigation_jobs", "review_cases", "outbox_events", "audit_records", "transactions"):
        db.execute(f"DELETE FROM {table} WHERE merchant_id = ANY(%s)", (merchants,))
    db.close()


def email(stack, name):
    return f"{name}-{stack.suffix}@risklens.test"


# ---- Sign-in -------------------------------------------------------------------------------------

def test_sign_in_creates_an_http_only_session_and_whoami_shows_the_analyst(stack):
    ana = email(stack, "ana")
    callback = stack.sign_in(ana)
    assert callback.status_code == 302 and callback.headers["location"] == "/cases"
    cookie = callback.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "path=/" in cookie
    token = callback.cookies[stack.settings.session_cookie_name]
    stored = stack.db.execute("SELECT token_sha256 FROM analyst_sessions WHERE email=%s", (ana,)).fetchone()
    assert stored["token_sha256"] == auth.token_hash(token) and token not in stored["token_sha256"]  # hash only
    who = stack.client.get("/v1/whoami", headers={"Cookie": f"risklens_session={token}"}).json()
    assert (who["identity"], who["email"], who["issuer"]) == ("analyst", ana, ISSUER)
    assert who["memberships"] == [{"merchant_id": stack.merchants[0], "role": "analyst"}]
    assert who["csrf_token"] and who["idle_expires_at"] <= who["expires_at"]


@pytest.mark.parametrize("override,code", [
    ({"aud": "someone-else"}, "INVALID_ID_TOKEN"),
    ({"iss": "https://evil.example"}, "INVALID_ID_TOKEN"),
    ({"nonce": "replayed-nonce"}, "INVALID_ID_TOKEN"),
    ({"exp": int(time.time()) - 3600}, "INVALID_ID_TOKEN"),
])
def test_invalid_id_tokens_are_refused_without_a_session(stack, override, code):
    stack.provider.overrides = override
    callback = stack.sign_in(email(stack, "eve"))
    assert callback.status_code == 302 and callback.headers["location"] == f"/?sign_in_error={code}"
    assert "set-cookie" not in callback.headers
    assert stack.db.execute("SELECT count(*) AS n FROM analyst_sessions WHERE email=%s",
                            (email(stack, "eve"),)).fetchone()["n"] == 0


def test_tokens_signed_by_another_key_and_unverified_emails_are_refused(stack):
    stack.provider.sign_with = stack.provider.other_key
    assert stack.sign_in(email(stack, "forged")).headers["location"] == "/?sign_in_error=INVALID_ID_TOKEN"
    stack.provider.sign_with = stack.provider.key
    assert stack.sign_in(email(stack, "unverified"), verified=False).headers["location"] == \
        "/?sign_in_error=EMAIL_NOT_VERIFIED"


def test_state_is_single_use_and_return_to_cannot_redirect_off_site(stack):
    login = stack.client.get("/auth/login", params={"return_to": "https://evil.example/steal"})
    code, state = stack.provider.authorize(login.headers["location"], email(stack, "ana"), "sub-ana")
    stack.member(email(stack, "ana"))
    first = stack.client.get("/auth/callback", params={"code": code, "state": state})
    assert first.headers["location"] == "/"  # an absolute URL is never used as the destination
    code2, _ = stack.provider.authorize(login.headers["location"], email(stack, "ana"), "sub-ana")
    replay = stack.client.get("/auth/callback", params={"code": code2, "state": state})
    assert replay.headers["location"] == "/?sign_in_error=INVALID_STATE"
    assert stack.client.get("/auth/callback", params={"error": "access_denied"}).headers["location"] == \
        "/?sign_in_error=PROVIDER_REFUSED"


def test_callback_is_refused_in_a_browser_that_did_not_start_the_sign_in(stack):
    """Login CSRF: an attacker's own code+state, opened in the victim's browser, must not sign the victim in."""
    stack.member(email(stack, "attacker"))
    login = stack.client.get("/auth/login")
    code, state = stack.provider.authorize(login.headers["location"], email(stack, "attacker"), "sub-attacker")
    stack.client.cookies.clear()  # the victim's browser never saw this sign-in start
    victim = stack.client.get("/auth/callback", params={"code": code, "state": state})
    assert victim.headers["location"] == "/?sign_in_error=INVALID_STATE"
    assert stack.settings.session_cookie_name not in victim.cookies


def test_sign_in_is_unavailable_when_not_configured(stack):
    # Explicitly unset: the environment may carry OIDC_* settings (a developer's .env.auth).
    plain = Settings(database_url=stack.settings.database_url, merchant_api_keys=stack.keys, _env_file=None,
                     oidc_issuer=None, oidc_client_id=None, oidc_client_secret=None, oidc_redirect_uri=None)
    with TestClient(create_app(plain), follow_redirects=False) as client:
        response = client.get("/auth/login")
    assert response.status_code == 503 and response.json()["detail"]["code"] == "SIGN_IN_NOT_CONFIGURED"


# ---- Permissions -----------------------------------------------------------------------------------

def test_viewer_reads_but_cannot_start_jobs_or_dispose(stack):
    case_id = stack.case()
    viewer = stack.session_headers(stack.sign_in(email(stack, "viewer"), role="viewer"))
    for path in ("", "/evidence", "/history", "/investigations", "/questions"):
        assert stack.client.get(f"/v1/cases/{case_id}{path}", headers=viewer).status_code == 200, path
    assert stack.client.get("/v1/overview", headers=viewer).status_code == 200
    started = stack.client.post(f"/v1/cases/{case_id}/investigations", headers=viewer)
    asked = stack.client.post(f"/v1/cases/{case_id}/questions", headers={**viewer, "Idempotency-Key": uuid4().hex},
                              json={"intent": "explain_decision", "question": "Why?"})
    disposed = stack.client.post(f"/v1/cases/{case_id}/disposition", headers=viewer,
                                 json={"action": "confirm_fraud", "expected_version": 1})
    assert [r.status_code for r in (started, asked, disposed)] == [403, 403, 403]
    assert disposed.json()["detail"]["code"] == "FORBIDDEN"
    assert stack.client.post("/v1/transactions", headers=viewer, json={}).status_code == 403  # ingestion is service-only


def test_analyst_can_act_and_the_audit_names_the_individual(stack):
    case_id = stack.case()
    ana = email(stack, "ana")
    analyst = stack.session_headers(stack.sign_in(ana))
    job = stack.client.post(f"/v1/cases/{case_id}/investigations", headers=analyst)
    assert job.status_code == 202
    done = stack.client.post(f"/v1/cases/{case_id}/disposition", headers=analyst,
                             json={"action": "confirm_fraud", "expected_version": 1})
    assert done.status_code == 200 and done.json()["disposition_by"] == f"analyst:{ana}"
    audit = {r["event_type"]: r["payload"] for r in stack.db.execute(
        "SELECT event_type, payload FROM audit_records WHERE merchant_id=%s", (stack.merchants[0],)).fetchall()}
    assert audit["investigation.requested"]["requested_by"]["email"] == ana
    assert audit["case.disposition_changed"]["actor"] == {
        "type": "analyst", "merchant_id": stack.merchants[0], "role": "analyst", "issuer": ISSUER,
        "subject": f"sub-{ana}", "email": ana, "individual_identity": ana}


def test_service_keys_ingest_and_automate_but_cannot_dispose(stack):
    case_id = stack.case()
    service = {"X-API-Key": stack.keys[stack.merchants[0]]}
    assert stack.client.post(f"/v1/cases/{case_id}/investigations", headers=service).status_code == 202
    refused = stack.client.post(f"/v1/cases/{case_id}/disposition", headers=service,
                                json={"action": "confirm_fraud", "expected_version": 1})
    assert refused.status_code == 403
    job = stack.db.execute("SELECT payload FROM audit_records WHERE merchant_id=%s AND event_type='investigation.requested'",
                           (stack.merchants[0],)).fetchone()
    assert job["payload"]["requested_by"]["type"] == "merchant_api_key"
    assert job["payload"]["requested_by"]["individual_identity"] is None


def test_unsafe_requests_need_the_csrf_token(stack):
    case_id = stack.case()
    analyst = stack.session_headers(stack.sign_in(email(stack, "ana")))
    for headers in ({k: v for k, v in analyst.items() if k != "X-CSRF-Token"}, {**analyst, "X-CSRF-Token": "wrong"}):
        response = stack.client.post(f"/v1/cases/{case_id}/disposition", headers=headers,
                                     json={"action": "confirm_fraud", "expected_version": 1})
        assert response.status_code == 403 and response.json()["detail"]["code"] == "CSRF"
    assert stack.client.get(f"/v1/cases/{case_id}", headers=analyst).json()["version"] == 1  # nothing changed


def test_cross_merchant_access_is_refused(stack):
    case_b = stack.case(tenant=1)
    ana = stack.session_headers(stack.sign_in(email(stack, "ana")))  # member of merchant A only
    other = {**ana, "X-RiskLens-Merchant": stack.merchants[1]}
    assert stack.client.get("/v1/cases", headers=other).json()["detail"]["code"] == "NOT_A_MEMBER"
    assert stack.client.get(f"/v1/cases/{case_b}", headers=ana).status_code == 404  # B's case through A
    assert stack.client.post(f"/v1/cases/{case_b}/disposition", headers=ana,
                             json={"action": "close", "expected_version": 1}).status_code == 404


def test_several_memberships_need_an_explicit_merchant(stack):
    multi = email(stack, "multi")
    stack.member(multi, tenant=1, role="viewer")
    headers = stack.session_headers(stack.sign_in(multi))  # analyst on A, viewer on B
    without = {k: v for k, v in headers.items() if k != "X-RiskLens-Merchant"}
    assert stack.client.get("/v1/cases", headers=without).json()["detail"]["code"] == "MERCHANT_REQUIRED"
    assert stack.client.get("/v1/cases", headers={**headers, "X-RiskLens-Merchant": stack.merchants[1]}).status_code == 200
    case_b = stack.case(tenant=1)
    viewer_on_b = {**headers, "X-RiskLens-Merchant": stack.merchants[1]}
    assert stack.client.post(f"/v1/cases/{case_b}/disposition", headers=viewer_on_b,
                             json={"action": "close", "expected_version": 1}).status_code == 403  # role is per merchant


def test_session_and_key_together_are_refused(stack):
    analyst = stack.session_headers(stack.sign_in(email(stack, "ana")))
    both = {**analyst, "X-API-Key": stack.keys[stack.merchants[0]]}
    assert stack.client.get("/v1/cases", headers=both).status_code == 400


# ---- Session lifetime -----------------------------------------------------------------------------

@pytest.mark.parametrize("expire", [
    "UPDATE analyst_sessions SET expires_at = now() - interval '1 second' WHERE email=%s",
    "UPDATE analyst_sessions SET last_seen_at = now() - interval '31 minutes' WHERE email=%s",
])
def test_expired_sessions_are_refused(stack, expire):
    ana = email(stack, "ana")
    headers = stack.session_headers(stack.sign_in(ana))
    stack.db.execute(expire, (ana,))
    response = stack.client.get("/v1/cases", headers=headers)
    assert response.status_code == 401 and response.json()["detail"]["code"] == "SESSION_EXPIRED"
    assert stack.client.get("/v1/whoami", headers={"Cookie": headers["Cookie"]}).status_code == 401


def test_logout_revokes_the_session_and_needs_the_csrf_token(stack):
    headers = stack.session_headers(stack.sign_in(email(stack, "ana")))
    refused = stack.client.post("/auth/logout", headers={"Cookie": headers["Cookie"]})
    assert refused.status_code == 403 and stack.client.get("/v1/cases", headers=headers).status_code == 200
    out = stack.client.post("/auth/logout", headers=headers)
    assert out.status_code == 200 and "risklens_session=\"\"" in out.headers["set-cookie"].replace("'", '"') \
        or "max-age=0" in out.headers["set-cookie"].lower()
    assert stack.client.get("/v1/cases", headers=headers).status_code == 401
    revoked = stack.db.execute("SELECT revoke_reason FROM analyst_sessions WHERE email=%s",
                               (email(stack, "ana"),)).fetchone()
    assert revoked["revoke_reason"] == "logout"


def test_revoked_membership_takes_effect_on_the_next_request(stack):
    ana = email(stack, "ana")
    headers = stack.session_headers(stack.sign_in(ana))
    assert stack.client.get("/v1/cases", headers=headers).status_code == 200
    auth.revoke(stack.db, issuer=ISSUER, email=ana, merchant_id=stack.merchants[0], actor="test")
    assert stack.client.get("/v1/cases", headers=headers).json()["detail"]["code"] == "NOT_A_MEMBER"
    events = stack.db.execute("SELECT action FROM analyst_membership_events WHERE email=%s ORDER BY id", (ana,)).fetchall()
    assert [e["action"] for e in events] == ["grant", "revoke"]

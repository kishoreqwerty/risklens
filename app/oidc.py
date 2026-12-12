"""OpenID Connect sign-in for analysts (authorization code flow with PKCE; the API is the client).

    GET  /auth/login?return_to=/cases   -> redirect to the identity provider
    GET  /auth/callback?code=&state=    -> validate, create a server-side session, set the cookie
    POST /auth/logout                   -> revoke the session (CSRF token required)

ID tokens are validated with joserfc (the JOSE library used by Authlib): signature against the
provider's published keys, issuer, audience, expiry and nonce; a verified email is required. State,
nonce and the PKCE verifier are stored server-side for 10 minutes and are single use.

`OIDC_INTERNAL_URL` lets the API reach the provider on another host for back-channel calls
(discovery, token, keys) while browsers and ID tokens use `OIDC_ISSUER` (local Compose: the browser
uses http://127.0.0.1:5556/dex, the API container http://dex:5556/dex).
"""

import base64
import hashlib
import secrets
import threading
import time
from urllib.parse import urlencode

import httpx
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet

from app.auth import token_hash

STATE_TTL_SECONDS = 600


class SignInError(Exception):
    """A sign-in that must be refused. `code` is safe to show; details are never echoed."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def safe_return_to(value: str | None) -> str:
    """Only same-origin relative paths: never an absolute or protocol-relative URL."""
    if not value or not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/"
    return value[:500]


class OIDCClient:
    def __init__(self, settings, http: httpx.Client | None = None):
        if not (settings.oidc_issuer and settings.oidc_client_id and settings.oidc_client_secret
                and settings.oidc_redirect_uri):
            raise SignInError("SIGN_IN_NOT_CONFIGURED")
        self.settings = settings
        self.issuer = settings.oidc_issuer.rstrip("/")
        self.http = http or httpx.Client(timeout=10)
        self._metadata: dict | None = None
        self._keys: tuple[float, KeySet] | None = None
        self._lock = threading.Lock()

    def _backchannel(self, url: str) -> str:
        internal = self.settings.oidc_internal_url
        if internal and url.startswith(self.issuer):
            return internal.rstrip("/") + url[len(self.issuer):]
        return url

    def metadata(self) -> dict:
        with self._lock:
            if self._metadata is None:
                response = self.http.get(self._backchannel(f"{self.issuer}/.well-known/openid-configuration"))
                response.raise_for_status()
                data = response.json()
                if data.get("issuer", "").rstrip("/") != self.issuer:
                    raise SignInError("ISSUER_MISMATCH")
                self._metadata = data
            return self._metadata

    def keys(self, refresh: bool = False) -> KeySet:
        with self._lock:
            if refresh or self._keys is None or time.monotonic() - self._keys[0] > 3600:
                response = self.http.get(self._backchannel(self._metadata_unlocked()["jwks_uri"]))
                response.raise_for_status()
                self._keys = (time.monotonic(), KeySet.import_key_set(response.json()))
            return self._keys[1]

    def _metadata_unlocked(self) -> dict:
        if self._metadata is None:
            raise SignInError("DISCOVERY_NOT_LOADED")
        return self._metadata

    def login_url(self, connection, return_to: str) -> tuple[str, str]:
        """Returns (authorization URL, state). The caller binds the state to the browser with a cookie."""
        metadata = self.metadata()
        state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        connection.execute("DELETE FROM auth_requests WHERE created_at < now() - make_interval(secs => %s)",
                           (STATE_TTL_SECONDS,))
        connection.execute("INSERT INTO auth_requests (state_sha256, nonce, code_verifier, return_to) "
                           "VALUES (%s,%s,%s,%s)", (token_hash(state), nonce, verifier, safe_return_to(return_to)))
        query = {"response_type": "code", "client_id": self.settings.oidc_client_id,
                 "redirect_uri": self.settings.oidc_redirect_uri, "scope": self.settings.oidc_scopes,
                 "state": state, "nonce": nonce, "code_challenge": challenge, "code_challenge_method": "S256"}
        return f"{metadata['authorization_endpoint']}?{urlencode(query)}", state

    def finish(self, connection, code: str, state: str) -> tuple[dict, str]:
        """Validate the callback. Returns (identity claims, return_to). Raises SignInError."""
        pending = connection.execute(
            "DELETE FROM auth_requests WHERE state_sha256=%s AND created_at > now() - make_interval(secs => %s) "
            "RETURNING nonce, code_verifier, return_to", (token_hash(state), STATE_TTL_SECONDS)).fetchone()
        if pending is None:
            raise SignInError("INVALID_STATE")
        metadata = self.metadata()
        try:
            response = self.http.post(
                self._backchannel(metadata["token_endpoint"]),
                data={"grant_type": "authorization_code", "code": code, "redirect_uri": self.settings.oidc_redirect_uri,
                      "code_verifier": pending["code_verifier"]},
                auth=(self.settings.oidc_client_id, self.settings.oidc_client_secret.get_secret_value()))
        except httpx.HTTPError as error:
            raise SignInError("PROVIDER_UNREACHABLE") from error
        if response.status_code != 200 or "id_token" not in response.json():
            raise SignInError("TOKEN_EXCHANGE_FAILED")
        claims = self.validate_id_token(response.json()["id_token"], pending["nonce"])
        return claims, pending["return_to"]

    def validate_id_token(self, id_token: str, nonce: str) -> dict:
        try:
            try:
                token = jwt.decode(id_token, self.keys(), algorithms=["RS256", "ES256"])
            except JoseError:
                token = jwt.decode(id_token, self.keys(refresh=True), algorithms=["RS256", "ES256"])  # key rotation
            jwt.JWTClaimsRegistry(
                leeway=60, iss={"essential": True, "value": self.issuer},
                aud={"essential": True, "value": self.settings.oidc_client_id},
                exp={"essential": True}, sub={"essential": True},
                nonce={"essential": True, "value": nonce}).validate(token.claims)
        except (JoseError, ValueError) as error:
            raise SignInError("INVALID_ID_TOKEN") from error
        claims = token.claims
        if not claims.get("email") or claims.get("email_verified") is not True:
            raise SignInError("EMAIL_NOT_VERIFIED")
        return {"issuer": claims["iss"], "subject": claims["sub"], "email": claims["email"].lower(),
                "name": claims.get("name")}

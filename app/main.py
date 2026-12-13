import hashlib
import hmac
import json
import logging
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID, uuid4

import httpx
import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from app import auth as authz
from app import cases
from app.database import connect
from app.limits import BodySizeLimit, RateLimiter
from app.model_policy import apply_policy
from app.oidc import OIDCClient, SignInError
from app.rules import Rules
from app.schemas import (
    CaseView,
    Decision,
    DispositionRequest,
    InvestigationView,
    TransactionInput,
    TransactionSummary,
)
from app.scoring import ModelService
from app.settings import Settings
from investigation import jobs, tools
from investigation.schemas import CaseQuestion
from investigation.versions import execution_versions
from observability import metrics as obs
from observability import tracing

# Version 2 adds decision.model_assessment and model_features. Version-1 events are kept as stored.
EVENT_SCHEMA_VERSION = 2
log = logging.getLogger("risklens.auth")


def configure_logging():
    # Uvicorn configures only its own loggers. Give application loggers (model loading,
    # fallbacks) a stderr handler so they reach `docker compose logs`. Never log keys.
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def create_app(settings: Settings | None = None):
    configure_logging()
    tracing.configure("risklens-api")  # only when RISKLENS_TRACING is set
    settings = settings or Settings()
    rules = Rules.load(settings.rules_path)
    # Load and validate the model bundle once per process, never inside a request.
    models = ModelService.from_settings(settings)

    @asynccontextmanager
    async def lifespan(app):
        pool = ConnectionPool(
            conninfo=settings.database_url,
            kwargs={
                "connect_timeout": settings.db_connect_timeout,
                "options": f"-c statement_timeout={settings.db_statement_timeout_ms}",
                "row_factory": dict_row,
            },
            min_size=1,
            max_size=settings.db_pool_max_size,
            timeout=settings.db_pool_timeout_seconds,
            open=False,
        )
        try:
            pool.open()
            with pool.connection() as connection:
                connection.execute("SELECT id FROM transactions LIMIT 0")
                if settings.rate_limit_requests:  # migration 013; fail at startup, not on every request
                    connection.execute("SELECT 1 FROM api_rate_limits LIMIT 0")
            app.state.db_pool = pool
            if obs.start_server_from_env():
                obs.register_once(
                    "database",
                    obs.DatabaseCollector(lambda: connect(settings), execution_versions()),
                )
            yield
        finally:
            pool.close()

    app = FastAPI(title="RiskLens", version="0.3.0", lifespan=lifespan)
    app.state.models = models  # scoring service (serving model and optional candidate); tests and introspection
    # Added before the metrics middleware below, so it runs inside it: 413s are counted in HTTP metrics.
    app.add_middleware(BodySizeLimit, max_bytes=settings.max_request_body_bytes)

    @app.middleware("http")
    async def observe(request, call_next):
        # Labels: method, the matched route *template* (never the concrete path or its IDs), status class.
        started = time.perf_counter()
        status = 500
        method = request.method if request.method in ("GET", "POST", "PUT", "PATCH", "DELETE") else "other"
        with tracing.span("http.request", {"http.method": method}) as current:
            try:
                response = await call_next(request)
                status = response.status_code
                return response
            finally:
                route = getattr(request.scope.get("route"), "path", None) or "unmatched"
                obs.HTTP_REQUESTS.labels(method, route, obs.status_class(status)).inc()
                obs.HTTP_DURATION.labels(method, route).observe(time.perf_counter() - started)
                tracing.set_attributes(current, {"http.route": route, "http.status_code": status})
                if status >= 500:
                    tracing.fail(current, "HTTP_5XX")

    # Authentication and permissions (app/auth.py): merchant API keys are service credentials;
    # analysts sign in through OpenID Connect and act with a per-merchant role.
    def database():
        return app.state.db_pool.connection()

    # Per-merchant rate limit (app/limits.py), applied after authentication on every route that uses
    # principal_for / merchant_for, i.e. every /v1 route except /v1/whoami. Tests may replace the clock.
    app.state.rate_limiter = RateLimiter(settings, database)

    def principal_for(permission: str):
        check = authz.require(permission, settings, database)

        def limited(principal: Annotated[authz.Principal, Depends(check)]) -> authz.Principal:
            app.state.rate_limiter.check(principal.merchant_id)
            return principal

        return limited

    def merchant_for(permission: str):
        check = principal_for(permission)

        def merchant_id(principal: Annotated[authz.Principal, Depends(check)]) -> str:
            return principal.merchant_id

        return merchant_id

    oidc_state: dict = {}

    def oidc() -> OIDCClient:
        if "client" not in oidc_state:
            oidc_state["client"] = OIDCClient(settings)
        return oidc_state["client"]

    app.state.set_oidc_http = lambda http: oidc_state.update(client=OIDCClient(settings, http))  # tests

    # The state is also kept in a short-lived cookie so a callback is only accepted in the browser that
    # started the sign-in (prevents login CSRF: a victim being signed in as an attacker via a forged link).
    signin_cookie = f"{settings.session_cookie_name}_signin"

    @app.get("/auth/login")
    def sign_in(return_to: str = "/"):
        """Redirect to the identity provider. 503 when analyst sign-in is not configured."""
        try:
            client = oidc()
            with database() as connection:
                url, state = client.login_url(connection, return_to)
        except SignInError as error:
            raise HTTPException(503, {"code": error.code, "message": "Analyst sign-in is not configured"}) from error
        except httpx.HTTPError as error:
            raise HTTPException(503, {"code": "PROVIDER_UNREACHABLE", "message": "Identity provider unreachable"}) from error
        response = RedirectResponse(url, status_code=302)
        response.set_cookie(signin_cookie, state, httponly=True, samesite="lax", secure=settings.session_cookie_secure,
                            path="/", max_age=600)
        return response

    @app.get("/auth/callback")
    def sign_in_callback(request: Request, state: str = "", code: str = "", error: str = ""):
        """Finish sign-in. Failures redirect to the dashboard with a short code, never provider details."""
        if error or not code or not state:
            return RedirectResponse("/?sign_in_error=PROVIDER_REFUSED", status_code=302)
        started_here = request.cookies.get(signin_cookie, "")
        if not hmac.compare_digest(started_here.encode(), state.encode()):
            log.warning("Analyst sign-in refused: state not started in this browser")
            return RedirectResponse("/?sign_in_error=INVALID_STATE", status_code=302)
        try:
            with database() as connection:
                identity, return_to = oidc().finish(connection, code, state)
                token, _ = authz.create_session(connection, settings, **identity)
        except SignInError as failure:
            log.warning("Analyst sign-in refused: %s", failure.code)
            return RedirectResponse(f"/?sign_in_error={failure.code}", status_code=302)
        response = RedirectResponse(return_to, status_code=302)
        response.delete_cookie(signin_cookie, path="/")
        response.set_cookie(settings.session_cookie_name, token, httponly=True, samesite="lax",
                            secure=settings.session_cookie_secure, path="/",
                            max_age=settings.session_absolute_hours * 3600)
        log.info("Analyst signed in (subject hash %s)", authz.token_hash(identity["subject"])[:12])
        return response

    @app.post("/auth/logout")
    def sign_out(request: Request):
        """Revoke the session (CSRF token required when a session exists) and clear the cookie."""
        token = request.cookies.get(settings.session_cookie_name)
        if token:
            with database() as connection:
                session = authz.load_session(connection, settings, token)
                if session is not None:
                    sent = request.headers.get(authz.CSRF_HEADER, "")
                    if not hmac.compare_digest(sent.encode(), session["csrf_token"].encode()):
                        raise HTTPException(403, {"code": "CSRF", "message": "Missing or invalid CSRF token"})
                    authz.revoke_session(connection, token, "logout")
        response = JSONResponse({"signed_out": True})
        response.delete_cookie(settings.session_cookie_name, path="/")
        return response

    @app.exception_handler(psycopg.OperationalError)
    @app.exception_handler(psycopg.errors.QueryCanceled)
    def database_unavailable(request, error):
        return JSONResponse(
            status_code=503,
            content={"detail": "Database unavailable; retry safely with the same idempotency key"},
        )

    @app.get("/health/live")
    def live():
        return {"status": "ok"}

    @app.get("/health/model")
    def model_health():
        """The scoring model this API process serves: status (loaded / unavailable with MODEL_NOT_CONFIGURED or
        MODEL_LOAD_FAILED), version, identity hash, thresholds and Isolation Forest mode (shadow unless enabled).
        Used by scripts/model_promote.py to verify a promotion or rollback. No secrets."""
        return models.describe()

    @app.get("/health/ready")
    def ready():
        with database() as connection:
            connection.execute("SELECT id FROM transactions LIMIT 0")
        return {"status": "ready"}

    def candidate_record(record, rule_action, rule_reasons, served_action):
        """Add what the candidate would have decided (same rules, its own threshold) to its shadow record."""
        if record is None:
            return None
        try:
            record = dict(record)
            record["serving_decision"] = served_action
            if record.get("status") == "scored" and models.candidate is not None and models.candidate.policy:
                would, would_reasons = apply_policy(rule_action, rule_reasons, record["fraud_probability"],
                                                    record["anomaly_score"], models.candidate.policy)
                record.update(would_decide=would, would_reason_codes=would_reasons, agrees=would == served_action)
            return record
        except Exception as error:  # noqa: BLE001 - never let shadow bookkeeping affect the decision
            log.warning("Candidate record failed: %s", type(error).__name__)
            return {"status": "error", "reason": "CANDIDATE_RECORD_ERROR", "serving_decision": served_action}

    def replay(connection, merchant_id, idempotency_key, fingerprint, response):
        existing = connection.execute(
            "SELECT request_hash, decision FROM transactions WHERE merchant_id=%s AND idempotency_key=%s",
            (merchant_id, idempotency_key),
        ).fetchone()
        if existing is None:
            return None
        if existing["request_hash"] != fingerprint:
            raise HTTPException(409, "Idempotency key already used for a different payload")
        response.status_code = 200
        response.headers["Idempotency-Replayed"] = "true"
        return existing["decision"]

    @app.post("/v1/transactions", response_model=Decision, status_code=201)
    def submit(
        transaction: TransactionInput,
        response: Response,
        merchant_id: Annotated[str, Depends(merchant_for("transactions:submit"))],
        idempotency_key: Annotated[str, Header(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")],
    ):
        payload = transaction.model_dump(mode="json")
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        fingerprint = hashlib.sha256(canonical.encode()).hexdigest()
        try:
            with database() as connection:
                # A retry returns the stored decision without re-scoring, so a model
                # change after the first attempt never alters the original result.
                stored = replay(connection, merchant_id, idempotency_key, fingerprint, response)
                if stored is not None:
                    return stored
                rule_action, rule_reasons = rules.evaluate(transaction)
                outcome = models.assess(connection, merchant_id, transaction)
                assessment = outcome.assessment
                action, reasons = apply_policy(
                    rule_action, rule_reasons, assessment.fraud_probability, assessment.anomaly_score, models.policy
                )
                decision = Decision(
                    transaction_id=str(uuid4()),
                    external_id=transaction.external_id,
                    decision=action,
                    reason_codes=reasons,
                    rules_version=rules.version,
                    rules_digest=rules.digest,
                    created_at=datetime.now(UTC),
                    model_assessment=assessment,
                ).model_dump(mode="json")
                # Candidate (shadow) model: recorded beside the decision, never part of it. The decision above
                # came from the rules and the serving assessment only.
                candidate = candidate_record(outcome.candidate, rule_action, rule_reasons, action)
                inserted = connection.execute(
                    "INSERT INTO transactions (id, merchant_id, external_id, idempotency_key, "
                    "request_hash, request, decision, account_id, occurred_at, candidate_assessment) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                    "ON CONFLICT (merchant_id, idempotency_key) DO NOTHING RETURNING id",
                    (
                        decision["transaction_id"],
                        merchant_id,
                        transaction.external_id,
                        idempotency_key,
                        fingerprint,
                        Jsonb(payload),
                        Jsonb(decision),
                        transaction.account_id,
                        transaction.occurred_at,
                        Jsonb(candidate) if candidate is not None else None,
                    ),
                ).fetchone()
                if inserted is None:
                    return replay(connection, merchant_id, idempotency_key, fingerprint, response)
                connection.execute(
                    "INSERT INTO audit_records (merchant_id,transaction_id,event_type,payload) "
                    "VALUES (%s,%s,%s,%s)",
                    (merchant_id, decision["transaction_id"], "decision.created", Jsonb(decision)),
                )
                event_id = str(uuid4())
                event = {
                    "event_id": event_id,
                    "schema_version": EVENT_SCHEMA_VERSION,
                    "event_type": "transaction.decided",
                    "merchant_id": merchant_id,
                    "account_id": transaction.account_id,
                    "transaction": payload,
                    "decision": decision,
                    # Feature values used for scoring (null when not scored), for audit and
                    # training/serving skew monitoring. Not returned in API responses.
                    "model_features": outcome.features,
                    # Optional shadow feature source result (Phase 3); null when disabled.
                    "shadow_features": outcome.shadow,
                }
                connection.execute(
                    "INSERT INTO outbox_events (id,merchant_id,transaction_id,event_type,schema_version,payload) "
                    "VALUES (%s,%s,%s,%s,%s,%s)",
                    (
                        event_id,
                        merchant_id,
                        decision["transaction_id"],
                        "transaction.decided",
                        EVENT_SCHEMA_VERSION,
                        Jsonb(event),
                    ),
                )
            response.headers["Idempotency-Replayed"] = "false"
            obs.record_decision(decision, outcome.shadow)
            return decision
        except psycopg.errors.UniqueViolation as error:
            # Leaving the connection block above has already rolled back the failed
            # transaction. A concurrent identical request can commit first and trip the
            # external_id constraint (ON CONFLICT covers only the idempotency key), so
            # re-read by merchant_id + idempotency_key in a new transaction: a matching
            # payload replays, a changed payload is 409, no row means a genuine
            # external_id duplicate under a different key (409).
            with database() as connection:
                replayed = replay(connection, merchant_id, idempotency_key, fingerprint, response)
            if replayed is not None:
                return replayed
            raise HTTPException(409, "External transaction ID already exists for this merchant") from error

    @app.get("/v1/transactions/{transaction_id}", response_model=Decision)
    def get_transaction(transaction_id: UUID, merchant_id: Annotated[str, Depends(merchant_for("transactions:read"))]):
        with database() as connection:
            record = connection.execute(
                "SELECT decision FROM transactions WHERE id=%s AND merchant_id=%s",
                (transaction_id, merchant_id),
            ).fetchone()
        if record is None:
            raise HTTPException(404, "Transaction not found")
        return record["decision"]

    @app.get("/v1/transactions", response_model=list[Decision])
    def list_transactions(
        merchant_id: Annotated[str, Depends(merchant_for("transactions:read"))],
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        offset: Annotated[int, Query(ge=0, le=10000)] = 0,
    ):
        with database() as connection:
            rows = connection.execute(
                "SELECT decision FROM transactions WHERE merchant_id=%s "
                "ORDER BY created_at DESC,id DESC LIMIT %s OFFSET %s",
                (merchant_id, limit, offset),
            ).fetchall()
        return [row["decision"] for row in rows]

    # ---- Cases and investigations (Phase 4) ------------------------------------------
    # Merchant identity comes only from the API key. Starting an investigation or asking a
    # question only records a job; investigations run in a separate worker and never affect
    # transaction scoring or payment decisions.

    def job_view(row) -> InvestigationView:
        return InvestigationView(job_id=str(row["id"]), case_id=str(row["case_id"]),
                                 **{k: row[k] for k in InvestigationView.model_fields if k not in ("job_id", "case_id")})

    def owned_case(connection, merchant_id, case_id):
        case = jobs.find_case(connection, merchant_id, case_id)
        if case is None:
            raise HTTPException(404, "Case not found")
        return case

    @app.get("/v1/whoami")
    def whoami(request: Request):
        """The caller: a merchant service key, or a signed-in analyst with memberships, the CSRF token for
        unsafe requests and the session's expiry. 401 when not signed in or the session expired."""
        token = request.cookies.get(settings.session_cookie_name)
        if token and not request.headers.get("X-API-Key"):
            with database() as connection:
                session = authz.load_session(connection, settings, token)
                if session is None:
                    raise HTTPException(401, {"code": "SESSION_EXPIRED", "message": "Session expired or signed out"})
                member_of = authz.memberships(connection, session["issuer"], session["email"])
            return {"identity": "analyst", "email": session["email"], "name": session["name"],
                    "subject": session["subject"], "issuer": session["issuer"], "memberships": member_of,
                    "permissions": {role: sorted(p for p, allowed in authz.PERMISSIONS.items() if role in allowed)
                                    for role in authz.ROLES},
                    "csrf_token": session["csrf_token"], **authz.session_expiry(session, settings)}
        principal, _ = authz.authenticate(request, settings, database)
        return {"identity": "merchant API key", "merchant_id": principal.merchant_id, "individual_identity": None,
                "note": "A service credential for ingestion and automation; it is not an analyst identity and "
                        "cannot record dispositions."}

    @app.get("/v1/overview")
    def get_overview(
        merchant_id: Annotated[str, Depends(merchant_for("data:read"))],
        start: Annotated[datetime | None, Query(alias="from")] = None,
        end: Annotated[datetime | None, Query(alias="to")] = None,
    ):
        """Merchant-scoped counts from stored rows; the range applies to decision time."""
        with database() as connection:
            return cases.overview(connection, merchant_id, start, end)

    @app.get("/v1/transaction-summaries", response_model=list[TransactionSummary])
    def list_transaction_summaries(
        response: Response,
        merchant_id: Annotated[str, Depends(merchant_for("data:read"))],
        decision: Annotated[str | None, Query(pattern="^(allow|review|block)$")] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        offset: Annotated[int, Query(ge=0, le=10000)] = 0,
    ):
        # Read-only dashboard view; GET /v1/transactions keeps returning the stored Decision objects.
        with database() as connection:
            rows, total = cases.list_transactions(connection, merchant_id, decision=decision, limit=limit,
                                                  offset=offset)
        response.headers["X-Total-Count"] = str(total)
        return rows

    @app.get("/v1/cases", response_model=list[CaseView])
    def list_cases(
        response: Response,
        merchant_id: Annotated[str, Depends(merchant_for("data:read"))],
        status: Annotated[str | None, Query(pattern="^(open|in_review|escalated|closed)$")] = None,
        decision: Annotated[str | None, Query(pattern="^(review|block)$")] = None,
        disposition: Annotated[str | None, Query(
            pattern="^(confirmed_fraud|legitimate|inconclusive|unlabeled)$")] = None,
        investigation: Annotated[str | None, Query(
            pattern="^(none|queued|running|completed|incomplete|failed)$")] = None,
        sort: Annotated[str, Query(pattern="^(created_desc|created_asc|amount_desc|amount_asc)$")] = "created_desc",
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        offset: Annotated[int, Query(ge=0, le=10000)] = 0,
    ):
        with database() as connection:
            rows, total = cases.list_cases(connection, merchant_id, status=status, decision=decision,
                                           disposition=disposition, investigation=investigation, sort=sort,
                                           limit=limit, offset=offset)
        response.headers["X-Total-Count"] = str(total)
        return rows

    @app.get("/v1/cases/{case_id}", response_model=CaseView)
    def get_case(case_id: UUID, merchant_id: Annotated[str, Depends(merchant_for("data:read"))]):
        with database() as connection:
            row = cases.get_case(connection, merchant_id, case_id)
        if row is None:
            raise HTTPException(404, "Case not found")
        return row

    @app.get("/v1/cases/{case_id}/evidence")
    def get_case_evidence(case_id: UUID, merchant_id: Annotated[str, Depends(merchant_for("data:read"))]):
        """The same read-only evidence the investigation tools return, scoped to this merchant.
        decision_time items were stored with the decision; retrieved_now items are read now."""
        with database() as connection:
            owned_case(connection, merchant_id, case_id)
            with connection.transaction():
                connection.execute("SET TRANSACTION READ ONLY")
                context = tools.ToolContext(connection, merchant_id, str(case_id))
                return {
                    "transaction": tools.get_transaction_evidence(context, tools.CaseArgs(case_id=case_id)),
                    "history": tools.get_account_history(context, tools.HistoryArgs(case_id=case_id, limit=50)),
                    "patterns": tools.inspect_fraud_patterns(context, tools.CaseArgs(case_id=case_id)),
                }

    @app.get("/v1/cases/{case_id}/history")
    def get_case_history(case_id: UUID, merchant_id: Annotated[str, Depends(merchant_for("data:read"))]):
        with database() as connection:
            records = cases.history(connection, merchant_id, case_id)
        if records is None:
            raise HTTPException(404, "Case not found")
        return records

    @app.post("/v1/cases/{case_id}/disposition", response_model=CaseView)
    def set_disposition(case_id: UUID, body: DispositionRequest,
                        principal: Annotated[authz.Principal, Depends(principal_for("cases:dispose"))]):
        merchant_id = principal.merchant_id
        with database() as connection:
            try:
                row = cases.apply_disposition(connection, merchant_id, case_id, body.action, body.expected_version,
                                              body.note, actor=principal.actor(), actor_label=principal.label())
            except cases.VersionConflict as conflict:
                raise HTTPException(409, {"code": "VERSION_CONFLICT", "message": str(conflict),
                                          "current_version": conflict.current["version"]}) from conflict
            except cases.TransitionError as error:
                raise HTTPException(409, {"code": "TRANSITION_NOT_ALLOWED", "message": str(error)}) from error
        if row is None:
            raise HTTPException(404, "Case not found")
        return row

    @app.get("/v1/cases/{case_id}/investigations", response_model=list[InvestigationView])
    def list_investigations(case_id: UUID, merchant_id: Annotated[str, Depends(merchant_for("data:read"))]):
        with database() as connection:
            owned_case(connection, merchant_id, case_id)
            return [job_view(r) for r in jobs.list_jobs(connection, merchant_id, case_id, "investigation")]

    @app.get("/v1/cases/{case_id}/questions", response_model=list[InvestigationView])
    def list_questions(case_id: UUID, merchant_id: Annotated[str, Depends(merchant_for("data:read"))]):
        with database() as connection:
            owned_case(connection, merchant_id, case_id)
            return [job_view(r) for r in jobs.list_jobs(connection, merchant_id, case_id, "question")]

    @app.get("/v1/cases/{case_id}/jobs/{job_id}/evidence")
    def get_job_evidence(case_id: UUID, job_id: UUID, merchant_id: Annotated[str, Depends(merchant_for("data:read"))]):
        """Evidence exactly as the run's tools returned it (snapshot stored when the job finished)."""
        with database() as connection:
            row = connection.execute(
                "SELECT evidence_snapshot FROM investigation_jobs WHERE id=%s AND merchant_id=%s AND case_id=%s",
                (job_id, merchant_id, case_id)).fetchone()
        if row is None:
            raise HTTPException(404, "Job not found")
        snapshot = row["evidence_snapshot"]
        return {"recorded": snapshot is not None, "items": snapshot or {},
                "note": None if snapshot is not None else "Evidence snapshot was not recorded for this run "
                                                          "(job finished before snapshots were stored)."}

    # Backpressure for new jobs (investigation/jobs.py): admission is atomic across API processes.
    queue_limits = jobs.QueueLimits(settings.investigation_queue_max_per_merchant,
                                    settings.investigation_queue_max_total,
                                    settings.investigation_queue_retry_after_seconds)

    def queue_full(kind: str, error: jobs.QueueFull) -> HTTPException:
        obs.JOBS_QUEUE_FULL.labels(kind, error.scope).inc()
        whose = "This merchant has" if error.scope == "merchant" else "The shared investigation queue has"
        return HTTPException(503, {"code": "QUEUE_FULL", "scope": error.scope,
                                   "message": f"{whose} {error.unfinished} unfinished jobs (limit {error.limit}). "
                                              "Nothing was created; retry after Retry-After seconds.",
                                   "limit": error.limit, "unfinished": error.unfinished,
                                   "retry_after_seconds": error.retry_after_seconds},
                             headers={"Retry-After": str(error.retry_after_seconds)})

    @app.post("/v1/cases/{case_id}/investigations", response_model=InvestigationView, status_code=202)
    def start_investigation(case_id: UUID, response: Response,
                            principal: Annotated[authz.Principal, Depends(principal_for("jobs:start"))]):
        merchant_id = principal.merchant_id
        try:
            with database() as connection:
                case = owned_case(connection, merchant_id, case_id)
                row, created = jobs.create_job(connection, merchant_id, case, "investigation",
                                               jobs.investigation_dedup_key(case_id), None, actor=principal.actor(),
                                               limits=queue_limits)
        except jobs.QueueFull as error:
            raise queue_full("investigation", error) from error
        if not created:
            response.status_code = 200
        return job_view(row)

    @app.get("/v1/cases/{case_id}/investigations/{job_id}", response_model=InvestigationView)
    def get_investigation(case_id: UUID, job_id: UUID, merchant_id: Annotated[str, Depends(merchant_for("data:read"))]):
        with database() as connection:
            row = jobs.get_job(connection, merchant_id, case_id, job_id, "investigation")
        if row is None:
            raise HTTPException(404, "Investigation not found")
        return job_view(row)

    @app.post("/v1/cases/{case_id}/questions", response_model=InvestigationView, status_code=202)
    def ask_question(
        case_id: UUID,
        body: CaseQuestion,
        response: Response,
        principal: Annotated[authz.Principal, Depends(principal_for("jobs:start"))],
        idempotency_key: Annotated[str, Header(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")],
    ):
        merchant_id = principal.merchant_id
        try:
            with database() as connection:
                case = owned_case(connection, merchant_id, case_id)
                row, created = jobs.create_job(connection, merchant_id, case, "question",
                                               f"question:{idempotency_key}", body.model_dump(),
                                               actor=principal.actor(), limits=queue_limits)
        except jobs.Conflict as error:
            raise HTTPException(409, str(error)) from error
        except jobs.QueueFull as error:
            raise queue_full("question", error) from error
        if not created:
            response.status_code = 200
        return job_view(row)

    @app.get("/v1/cases/{case_id}/questions/{job_id}", response_model=InvestigationView)
    def get_question(case_id: UUID, job_id: UUID, merchant_id: Annotated[str, Depends(merchant_for("data:read"))]):
        with database() as connection:
            row = jobs.get_job(connection, merchant_id, case_id, job_id, "question")
        if row is None:
            raise HTTPException(404, "Question not found")
        return job_view(row)

    return app

import hashlib
import hmac
import json
import logging
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID, uuid4

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from psycopg.types.json import Jsonb

from app import cases
from app.database import connect
from app.model_policy import apply_policy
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
        # Explicit migration command owns DDL. Fail startup on missing schema.
        with connect(settings) as connection:
            connection.execute("SELECT id FROM transactions LIMIT 0")
        # Metrics listener on a separate port, only when METRICS_PORT is set (Phase 6).
        if obs.start_server_from_env():
            obs.register_once("database", obs.DatabaseCollector(lambda: connect(settings), execution_versions()))
        yield

    app = FastAPI(title="RiskLens", version="0.3.0", lifespan=lifespan)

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

    def merchant(x_api_key: Annotated[str | None, Header()] = None):
        if x_api_key:
            for merchant_id, expected in settings.merchant_api_keys.items():
                if hmac.compare_digest(x_api_key.encode(), expected.encode()):
                    return merchant_id
        raise HTTPException(401, "Invalid API key")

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

    @app.get("/health/ready")
    def ready():
        with connect(settings) as connection:
            connection.execute("SELECT id FROM transactions LIMIT 0")
        return {"status": "ready"}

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
        merchant_id: Annotated[str, Depends(merchant)],
        idempotency_key: Annotated[str, Header(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")],
    ):
        payload = transaction.model_dump(mode="json")
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        fingerprint = hashlib.sha256(canonical.encode()).hexdigest()
        try:
            with connect(settings) as connection:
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
                inserted = connection.execute(
                    "INSERT INTO transactions (id, merchant_id, external_id, idempotency_key, "
                    "request_hash, request, decision, account_id, occurred_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) "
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
            with connect(settings) as connection:
                replayed = replay(connection, merchant_id, idempotency_key, fingerprint, response)
            if replayed is not None:
                return replayed
            raise HTTPException(409, "External transaction ID already exists for this merchant") from error

    @app.get("/v1/transactions/{transaction_id}", response_model=Decision)
    def get_transaction(transaction_id: UUID, merchant_id: Annotated[str, Depends(merchant)]):
        with connect(settings) as connection:
            record = connection.execute(
                "SELECT decision FROM transactions WHERE id=%s AND merchant_id=%s",
                (transaction_id, merchant_id),
            ).fetchone()
        if record is None:
            raise HTTPException(404, "Transaction not found")
        return record["decision"]

    @app.get("/v1/transactions", response_model=list[Decision])
    def list_transactions(
        merchant_id: Annotated[str, Depends(merchant)],
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        offset: Annotated[int, Query(ge=0, le=10000)] = 0,
    ):
        with connect(settings) as connection:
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
    def whoami(merchant_id: Annotated[str, Depends(merchant)]):
        """What the API key identifies: a merchant only, never an individual analyst."""
        return {"merchant_id": merchant_id, "identity": "merchant API key",
                "individual_identity": None, "roles": None,
                "note": "Authentication identifies the merchant only; analyst identity and roles are not implemented."}

    @app.get("/v1/overview")
    def get_overview(
        merchant_id: Annotated[str, Depends(merchant)],
        start: Annotated[datetime | None, Query(alias="from")] = None,
        end: Annotated[datetime | None, Query(alias="to")] = None,
    ):
        """Merchant-scoped counts from stored rows; the range applies to decision time."""
        with connect(settings) as connection:
            return cases.overview(connection, merchant_id, start, end)

    @app.get("/v1/transaction-summaries", response_model=list[TransactionSummary])
    def list_transaction_summaries(
        response: Response,
        merchant_id: Annotated[str, Depends(merchant)],
        decision: Annotated[str | None, Query(pattern="^(allow|review|block)$")] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        offset: Annotated[int, Query(ge=0, le=10000)] = 0,
    ):
        # Read-only dashboard view; GET /v1/transactions keeps returning the stored Decision objects.
        with connect(settings) as connection:
            rows, total = cases.list_transactions(connection, merchant_id, decision=decision, limit=limit,
                                                  offset=offset)
        response.headers["X-Total-Count"] = str(total)
        return rows

    @app.get("/v1/cases", response_model=list[CaseView])
    def list_cases(
        response: Response,
        merchant_id: Annotated[str, Depends(merchant)],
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
        with connect(settings) as connection:
            rows, total = cases.list_cases(connection, merchant_id, status=status, decision=decision,
                                           disposition=disposition, investigation=investigation, sort=sort,
                                           limit=limit, offset=offset)
        response.headers["X-Total-Count"] = str(total)
        return rows

    @app.get("/v1/cases/{case_id}", response_model=CaseView)
    def get_case(case_id: UUID, merchant_id: Annotated[str, Depends(merchant)]):
        with connect(settings) as connection:
            row = cases.get_case(connection, merchant_id, case_id)
        if row is None:
            raise HTTPException(404, "Case not found")
        return row

    @app.get("/v1/cases/{case_id}/evidence")
    def get_case_evidence(case_id: UUID, merchant_id: Annotated[str, Depends(merchant)]):
        """The same read-only evidence the investigation tools return, scoped to this merchant.
        decision_time items were stored with the decision; retrieved_now items are read now."""
        with connect(settings) as connection:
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
    def get_case_history(case_id: UUID, merchant_id: Annotated[str, Depends(merchant)]):
        with connect(settings) as connection:
            records = cases.history(connection, merchant_id, case_id)
        if records is None:
            raise HTTPException(404, "Case not found")
        return records

    @app.post("/v1/cases/{case_id}/disposition", response_model=CaseView)
    def set_disposition(case_id: UUID, body: DispositionRequest, merchant_id: Annotated[str, Depends(merchant)]):
        with connect(settings) as connection:
            try:
                row = cases.apply_disposition(connection, merchant_id, case_id, body.action, body.expected_version,
                                              body.note)
            except cases.VersionConflict as conflict:
                raise HTTPException(409, {"code": "VERSION_CONFLICT", "message": str(conflict),
                                          "current_version": conflict.current["version"]}) from conflict
            except cases.TransitionError as error:
                raise HTTPException(409, {"code": "TRANSITION_NOT_ALLOWED", "message": str(error)}) from error
        if row is None:
            raise HTTPException(404, "Case not found")
        return row

    @app.get("/v1/cases/{case_id}/investigations", response_model=list[InvestigationView])
    def list_investigations(case_id: UUID, merchant_id: Annotated[str, Depends(merchant)]):
        with connect(settings) as connection:
            owned_case(connection, merchant_id, case_id)
            return [job_view(r) for r in jobs.list_jobs(connection, merchant_id, case_id, "investigation")]

    @app.get("/v1/cases/{case_id}/questions", response_model=list[InvestigationView])
    def list_questions(case_id: UUID, merchant_id: Annotated[str, Depends(merchant)]):
        with connect(settings) as connection:
            owned_case(connection, merchant_id, case_id)
            return [job_view(r) for r in jobs.list_jobs(connection, merchant_id, case_id, "question")]

    @app.get("/v1/cases/{case_id}/jobs/{job_id}/evidence")
    def get_job_evidence(case_id: UUID, job_id: UUID, merchant_id: Annotated[str, Depends(merchant)]):
        """Evidence exactly as the run's tools returned it (snapshot stored when the job finished)."""
        with connect(settings) as connection:
            row = connection.execute(
                "SELECT evidence_snapshot FROM investigation_jobs WHERE id=%s AND merchant_id=%s AND case_id=%s",
                (job_id, merchant_id, case_id)).fetchone()
        if row is None:
            raise HTTPException(404, "Job not found")
        snapshot = row["evidence_snapshot"]
        return {"recorded": snapshot is not None, "items": snapshot or {},
                "note": None if snapshot is not None else "Evidence snapshot was not recorded for this run "
                                                          "(job finished before snapshots were stored)."}

    @app.post("/v1/cases/{case_id}/investigations", response_model=InvestigationView, status_code=202)
    def start_investigation(case_id: UUID, response: Response, merchant_id: Annotated[str, Depends(merchant)]):
        with connect(settings) as connection:
            case = owned_case(connection, merchant_id, case_id)
            row, created = jobs.create_job(connection, merchant_id, case, "investigation",
                                           jobs.investigation_dedup_key(case_id), None)
        if not created:
            response.status_code = 200
        return job_view(row)

    @app.get("/v1/cases/{case_id}/investigations/{job_id}", response_model=InvestigationView)
    def get_investigation(case_id: UUID, job_id: UUID, merchant_id: Annotated[str, Depends(merchant)]):
        with connect(settings) as connection:
            row = jobs.get_job(connection, merchant_id, case_id, job_id, "investigation")
        if row is None:
            raise HTTPException(404, "Investigation not found")
        return job_view(row)

    @app.post("/v1/cases/{case_id}/questions", response_model=InvestigationView, status_code=202)
    def ask_question(
        case_id: UUID,
        body: CaseQuestion,
        response: Response,
        merchant_id: Annotated[str, Depends(merchant)],
        idempotency_key: Annotated[str, Header(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")],
    ):
        with connect(settings) as connection:
            case = owned_case(connection, merchant_id, case_id)
            try:
                row, created = jobs.create_job(connection, merchant_id, case, "question",
                                               f"question:{idempotency_key}", body.model_dump())
            except jobs.Conflict as error:
                raise HTTPException(409, str(error)) from error
        if not created:
            response.status_code = 200
        return job_view(row)

    @app.get("/v1/cases/{case_id}/questions/{job_id}", response_model=InvestigationView)
    def get_question(case_id: UUID, job_id: UUID, merchant_id: Annotated[str, Depends(merchant)]):
        with connect(settings) as connection:
            row = jobs.get_job(connection, merchant_id, case_id, job_id, "question")
        if row is None:
            raise HTTPException(404, "Question not found")
        return job_view(row)

    return app

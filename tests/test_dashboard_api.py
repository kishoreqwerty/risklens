"""Phase 5 dashboard endpoints against real PostgreSQL: queue, overview, evidence, dispositions."""

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.database import migrate
from app.main import create_app
from app.settings import Settings
from streaming.cases import reconcile

ISSUER = "https://idp.risklens.test"

pytestmark = pytest.mark.integration


@pytest.fixture
def dash():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to run PostgreSQL integration tests")
    suffix = uuid4().hex[:10]
    merchants = [f"dash-a-{suffix}", f"dash-b-{suffix}"]
    keys = {m: uuid4().hex for m in merchants}
    settings = Settings(database_url=url, merchant_api_keys=keys, _env_file=None)
    migrate(settings)
    db = psycopg.connect(url, autocommit=True, row_factory=dict_row)
    client = TestClient(create_app(settings))
    client.__enter__()

    def headers(tenant=0, **extra):
        return {"X-API-Key": keys[merchants[tenant]], **extra}

    def case(amount=100000, tenant=0, account="acct-1"):
        body = {"external_id": uuid4().hex, "account_id": account, "amount_minor": amount, "currency": "USD",
                "merchant_category": "retail", "occurred_at": datetime.now(UTC).isoformat()}
        decided = client.post("/v1/transactions", json=body, headers=headers(tenant, **{"Idempotency-Key": uuid4().hex}))
        assert decided.status_code == 201
        reconcile(db, merchants[tenant])
        row = db.execute("SELECT id FROM review_cases WHERE transaction_id=%s",
                         (decided.json()["transaction_id"],)).fetchone()
        return str(row["id"]) if row else None

    analysts = []

    def analyst(tenant=0, role="analyst"):
        """Headers of a signed-in analyst (test session and membership created through app.auth)."""
        from app import auth

        email = f"{role}-{tenant}-{suffix}@risklens.test"
        auth.grant(db, issuer=ISSUER, email=email, merchant_id=merchants[tenant], role=role, actor="test")
        token, session = auth.create_session(db, settings, issuer=ISSUER, subject=f"sub-{email}", email=email,
                                             name=None)
        analysts.append(email)
        return {"Cookie": f"{settings.session_cookie_name}={token}", "X-CSRF-Token": session["csrf_token"],
                "X-RiskLens-Merchant": merchants[tenant], "email": email}

    acting = {}
    signing_in = threading.Lock()

    def dispose(case_id, action, version, tenant=0):
        # Concurrent callers share one analyst; the lock keeps them from both creating it on the
        # shared fixture connection `db` (interleaved transactions on one connection fail).
        with signing_in:
            if tenant not in acting:
                acting[tenant] = analyst(tenant)
        sent = {k: v for k, v in acting[tenant].items() if k != "email"}
        return client.post(f"/v1/cases/{case_id}/disposition", headers=sent,
                           json={"action": action, "expected_version": version})

    yield SimpleNamespace(client=client, db=db, merchants=merchants, headers=headers, case=case, dispose=dispose,
                          url=url, analyst=analyst, acting=acting, settings=settings)
    for email in analysts:
        db.execute("DELETE FROM analyst_sessions WHERE email=%s", (email,))
        db.execute("DELETE FROM analyst_memberships WHERE email=%s", (email,))
        db.execute("DELETE FROM analyst_membership_events WHERE email=%s", (email,))
    client.__exit__(None, None, None)
    jobs = [str(r["id"]) for r in db.execute("SELECT id FROM investigation_jobs WHERE merchant_id = ANY(%s)",
                                             (merchants,)).fetchall()]
    # The LangGraph checkpoint tables exist only once a checkpointer has run (not on a fresh CI database).
    for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
        if db.execute("SELECT to_regclass(%s) AS t", (table,)).fetchone()["t"] is not None:
            db.execute(f"DELETE FROM {table} WHERE thread_id = ANY(%s)", (jobs,))
    db.execute("DELETE FROM provider_calls WHERE job_id::text = ANY(%s)", (jobs,))
    for table in ("investigation_jobs", "review_cases", "outbox_events", "audit_records", "transactions"):
        db.execute(f"DELETE FROM {table} WHERE merchant_id = ANY(%s)", (merchants,))
    db.close()


def test_case_queue_returns_503_when_pool_is_full_and_recovers(dash):
    pool = dash.client.app.state.db_pool
    headers = dash.headers()

    def read_queue():
        return dash.client.get("/v1/cases", headers=headers, params={"limit": 1})

    assert read_queue().status_code == 200
    with ExitStack() as held:
        for _ in range(pool.max_size):
            held.enter_context(pool.connection())
        assert read_queue().status_code == 503
    assert read_queue().status_code == 200


def test_pool_size_and_checkout_timeout_come_from_settings(dash):
    # DB_POOL_MAX_SIZE=1 and a short DB_POOL_TIMEOUT_SECONDS: holding the single connection makes
    # the next request wait that long and return 503; releasing it makes the same request succeed.
    small = dash.settings.model_copy(update={"db_pool_max_size": 1, "db_pool_timeout_seconds": 0.2})
    with TestClient(create_app(small)) as client:
        pool = client.app.state.db_pool
        assert (pool.max_size, pool.timeout) == (1, 0.2)

        def read_queue():
            return client.get("/v1/cases", headers=dash.headers(), params={"limit": 1})

        assert read_queue().status_code == 200
        with pool.connection():
            assert read_queue().status_code == 503
        assert read_queue().status_code == 200


def test_queue_filters_sorting_pagination_and_amounts(dash):
    review = dash.case(100000)  # rule review at the threshold
    block = dash.case(500000)  # simulated block
    small = dash.case(150000)
    assert dash.case(2500) is None  # allowed: no case
    response = dash.client.get("/v1/cases", headers=dash.headers(), params={"sort": "amount_desc", "limit": 2})
    assert response.headers["X-Total-Count"] == "3"
    rows = response.json()
    assert [r["case_id"] for r in rows] == [block, small]
    assert (rows[0]["amount_minor"], rows[0]["amount_major"], rows[0]["currency"]) == (500000, "5000.00", "USD")
    assert rows[0]["decision"] == "block" and rows[0]["simulated_action"] == "simulated_block"
    page2 = dash.client.get("/v1/cases", headers=dash.headers(), params={"sort": "amount_desc", "limit": 2,
                                                                         "offset": 2}).json()
    assert [r["case_id"] for r in page2] == [review]
    assert page2[0]["amount_major"] == "1000.00" and page2[0]["allowed_actions"] == [
        "confirm_fraud", "false_positive", "escalate", "close"]
    filtered = dash.client.get("/v1/cases", headers=dash.headers(), params={"decision": "block"})
    assert filtered.headers["X-Total-Count"] == "1" and filtered.json()[0]["case_id"] == block
    assert dash.client.get("/v1/cases", headers=dash.headers(),
                           params={"investigation": "none", "disposition": "unlabeled"}).headers["X-Total-Count"] == "3"
    assert dash.client.get("/v1/cases", headers=dash.headers(), params={"sort": "drop table"}).status_code == 422


def test_overview_counts_come_from_stored_rows(dash):
    dash.case(100000)
    dash.case(500000)
    dash.case(2500)
    view = dash.client.get("/v1/overview", headers=dash.headers()).json()
    assert view["range"]["label"] == "All time" and "decision time" in view["range"]["field"]
    assert view["transactions"] == {"total": 3, "by_decision": {"review": 1, "block": 1, "allow": 1}}
    assert view["cases"]["total"] == 2 and view["cases"]["by_disposition"] == {"unlabeled": 2}
    assert view["cases"]["by_simulated_action"] == {"none": 1, "simulated_block": 1}
    assert view["investigations"] == {"total": 0, "by_status": {}, "by_provider": {}}
    assert "decision time" in view["range"]["basis"] and "not by when" in view["range"]["basis"]
    future = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    empty = dash.client.get("/v1/overview", headers=dash.headers(), params={"from": future}).json()
    assert empty["transactions"]["total"] == 0 and empty["range"]["label"] is None


def test_every_case_endpoint_is_merchant_scoped(dash):
    case_a = dash.case(100000, tenant=0)
    dash.case(100000, tenant=1)
    for path in ("", "/evidence", "/history", "/investigations", "/questions"):
        assert dash.client.get(f"/v1/cases/{case_a}{path}", headers=dash.headers(1)).status_code == 404, path
    assert dash.dispose(case_a, "confirm_fraud", 1, tenant=1).status_code == 404
    assert case_a not in {c["case_id"] for c in dash.client.get("/v1/cases", headers=dash.headers(1)).json()}
    assert dash.client.get("/v1/overview", headers=dash.headers(1)).json()["cases"]["total"] == 1
    assert dash.client.get(f"/v1/cases/{case_a}", headers=dash.headers(0)).json()["version"] == 1


def test_disposition_semantics_audit_and_feedback_event(dash):
    case_id = dash.case(100000)
    labelled = dash.dispose(case_id, "confirm_fraud", 1)
    assert labelled.status_code == 200
    body = labelled.json()
    assert (body["analyst_disposition"], body["case_status"], body["version"]) == ("confirmed_fraud", "in_review", 2)
    assert body["disposition_by"] == f"analyst:{dash.acting[0]['email']}"  # the individual, not the merchant
    relabelled = dash.dispose(case_id, "false_positive", 2).json()
    assert (relabelled["analyst_disposition"], relabelled["case_status"]) == ("legitimate", "in_review")
    closed = dash.dispose(case_id, "close", 3).json()
    assert (closed["case_status"], closed["analyst_disposition"], closed["allowed_actions"]) == (
        "closed", "legitimate", [])
    assert closed["closed_at"] is not None
    blocked = dash.dispose(case_id, "escalate", 4)
    assert blocked.status_code == 409 and blocked.json()["detail"]["code"] == "TRANSITION_NOT_ALLOWED"
    history = dash.client.get(f"/v1/cases/{case_id}/history", headers=dash.headers()).json()
    changes = [h for h in history if h["event_type"] == "case.disposition_changed"]
    assert [c["payload"]["action"] for c in changes] == ["confirm_fraud", "false_positive", "close"]
    actor = changes[0]["payload"]["actor"]
    assert (actor["type"], actor["email"], actor["role"], actor["issuer"]) == (
        "analyst", dash.acting[0]["email"], "analyst", ISSUER)
    events = dash.db.execute("SELECT schema_version, payload FROM outbox_events WHERE merchant_id=%s AND "
                             "event_type='case.disposition_changed' ORDER BY created_at", (dash.merchants[0],)).fetchall()
    assert [e["payload"]["current"]["version"] for e in events] == [2, 3, 4]
    assert all(e["schema_version"] == 1 and e["payload"]["account_id"] == "acct-1" for e in events)


def test_escalation_is_independent_of_the_fraud_label(dash):
    case_id = dash.case(100000)
    escalated = dash.dispose(case_id, "escalate", 1).json()
    assert (escalated["case_status"], escalated["analyst_disposition"]) == ("escalated", None)
    assert escalated["allowed_actions"] == ["confirm_fraud", "false_positive", "close"]
    labelled = dash.dispose(case_id, "confirm_fraud", 2).json()
    assert (labelled["case_status"], labelled["analyst_disposition"]) == ("escalated", "confirmed_fraud")
    closed_unlabelled = dash.case(100000, account="acct-2")
    closed = dash.dispose(closed_unlabelled, "close", 1).json()
    assert (closed["case_status"], closed["analyst_disposition"]) == ("closed", None)  # closure is not a label


def test_concurrent_edits_cannot_silently_overwrite(dash):
    case_id = dash.case(100000)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda action: dash.dispose(case_id, action, 1), ["confirm_fraud", "false_positive"]))
    codes = sorted(r.status_code for r in results)
    assert codes == [200, 409]
    conflict = next(r for r in results if r.status_code == 409).json()["detail"]
    assert conflict == {"code": "VERSION_CONFLICT", "message": "Case was changed by another request",
                        "current_version": 2}
    count = dash.db.execute("SELECT count(*) AS n FROM audit_records WHERE merchant_id=%s AND "
                            "event_type='case.disposition_changed'", (dash.merchants[0],)).fetchone()["n"]
    assert count == 1


def test_disposition_writes_are_atomic(dash, monkeypatch):
    from app import cases

    case_id = dash.case(100000)
    real = cases.Jsonb

    def failing(value):
        if isinstance(value, dict) and value.get("event_type") == "case.disposition_changed":
            raise RuntimeError("injected outbox failure")
        return real(value)

    monkeypatch.setattr(cases, "Jsonb", failing)
    with pytest.raises(RuntimeError, match="injected"):
        dash.dispose(case_id, "confirm_fraud", 1)
    monkeypatch.setattr(cases, "Jsonb", real)
    view = dash.client.get(f"/v1/cases/{case_id}", headers=dash.headers()).json()
    assert (view["version"], view["analyst_disposition"], view["case_status"]) == (1, None, "open")
    assert dash.db.execute("SELECT count(*) AS n FROM audit_records WHERE merchant_id=%s AND "
                           "event_type='case.disposition_changed'", (dash.merchants[0],)).fetchone()["n"] == 0


def test_case_evidence_labels_decision_time_and_retrieved_now(dash):
    case_id = dash.case(100000)
    evidence = dash.client.get(f"/v1/cases/{case_id}/evidence", headers=dash.headers()).json()
    snapshots = {e["evidence_id"].rsplit(":", 1)[-1]: e["snapshot"] for e in evidence["transaction"]["evidence"]}
    assert snapshots["decision"] == snapshots["request"] == "decision_time" and snapshots["status"] == "retrieved_now"
    request = next(e for e in evidence["transaction"]["evidence"] if e["evidence_id"].endswith(":request"))
    assert request["data"]["amount_major"] == "1000.00"
    assistance = next(e for e in evidence["transaction"]["evidence"] if e["evidence_id"].endswith(":model_assessment"))
    assert assistance["data"]["fraud_probability"] is None  # rules-only: unavailable, never zero
    assert all(e["snapshot"] == "retrieved_now" for e in evidence["history"]["evidence"])
    assert {e["data"]["indicator"] for e in evidence["patterns"]["evidence"]} >= {"category_not_seen_in_window"}


def test_investigation_evidence_snapshot_is_inspectable(dash):
    from investigation.providers import FakeProvider
    from investigation.settings import InvestigationSettings
    from investigation.worker import Worker

    case_id = dash.case(100000)
    job = dash.client.post(f"/v1/cases/{case_id}/investigations", headers=dash.headers()).json()
    settings = InvestigationSettings(database_url=dash.url, investigation_provider="fake", _env_file=None)
    worker = Worker(settings, provider=FakeProvider(), sleep=lambda seconds: None)
    try:
        worker.run_once()
    finally:
        worker.close()
    listed = dash.client.get(f"/v1/cases/{case_id}/investigations", headers=dash.headers()).json()
    assert [j["job_id"] for j in listed] == [job["job_id"]] and listed[0]["versions"]["provider"] == "fake"
    snapshot = dash.client.get(f"/v1/cases/{case_id}/jobs/{job['job_id']}/evidence", headers=dash.headers()).json()
    assert snapshot["recorded"] is True
    cited = listed[0]["result"]["result"]["evidence_references"]
    assert cited and set(cited) <= set(snapshot["items"])
    queue = dash.client.get("/v1/cases", headers=dash.headers(), params={"investigation": "completed"}).json()
    assert queue[0]["latest_investigation"]["provider"] == "fake"
    assert dash.client.get(f"/v1/cases/{case_id}/jobs/{job['job_id']}/evidence", headers=dash.headers(1)).status_code \
        == 404


def test_whoami_identifies_a_service_key_as_a_merchant_only(dash):
    body = dash.client.get("/v1/whoami", headers=dash.headers()).json()
    assert body["merchant_id"] == dash.merchants[0] and body["individual_identity"] is None
    assert body["identity"] == "merchant API key"
    assert dash.client.get("/v1/whoami").status_code == 401


def test_transaction_summaries_are_merchant_scoped_with_amounts_and_cases(dash):
    review = dash.case(100000)
    assert dash.case(2500) is None  # allowed: no case
    other = dash.case(500000, tenant=1)
    response = dash.client.get("/v1/transaction-summaries", headers=dash.headers())
    assert response.status_code == 200
    assert response.headers["X-Total-Count"] == "2"
    rows = response.json()
    assert [r["decision"] for r in rows] == ["allow", "review"]  # newest first
    allowed, reviewed = rows
    assert allowed["case_id"] is None and allowed["simulated_action"] == "none"
    assert reviewed["case_id"] == review and reviewed["case_status"] == "open"
    assert (reviewed["amount_minor"], reviewed["amount_major"], reviewed["currency"]) == (100000, "1000.00", "USD")
    # Rules-only test API: no model score, reported as null rather than zero.
    assert reviewed["fraud_probability"] is None
    filtered = dash.client.get("/v1/transaction-summaries", headers=dash.headers(), params={"decision": "review"})
    assert filtered.headers["X-Total-Count"] == "1" and filtered.json()[0]["case_id"] == review
    theirs = dash.client.get("/v1/transaction-summaries", headers=dash.headers(1)).json()
    assert [r["case_id"] for r in theirs] == [other]
    assert dash.client.get("/v1/transaction-summaries", headers=dash.headers(),
                           params={"decision": "maybe"}).status_code == 422


def test_overview_separates_fake_live_and_unrun_investigations(dash):
    case_id = dash.case(100000)
    tx = dash.db.execute("SELECT transaction_id FROM review_cases WHERE id=%s", (case_id,)).fetchone()["transaction_id"]
    for status, versions in (("completed", {"provider": "fake", "live": False}),
                             ("incomplete", {"provider": "openai", "live": True}),
                             ("failed", {})):
        dash.db.execute(
            "INSERT INTO investigation_jobs (id, merchant_id, case_id, transaction_id, kind, dedup_key, request_hash, "
            "status, versions, finished_at) VALUES (%s,%s,%s,%s,'investigation',%s,'h',%s,%s,now())",
            (str(uuid4()), dash.merchants[0], case_id, tx, uuid4().hex, status, Jsonb(versions)))
    view = dash.client.get("/v1/overview", headers=dash.headers()).json()["investigations"]
    assert view["total"] == 3
    assert view["by_provider"] == {"fake": {"completed": 1}, "live_model": {"incomplete": 1},
                                   "no_provider": {"failed": 1}}

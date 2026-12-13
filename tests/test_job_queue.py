"""Investigation and question job backpressure (Phase 7), both submission paths, against real PostgreSQL.

Small limits: 2 unfinished jobs per merchant, 3 in the shared queue, Retry-After 30 s. The fake provider runs the
worker. Concurrent submissions start together behind a threading.Barrier.
"""

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from app.database import migrate
from app.main import create_app
from app.settings import Settings
from investigation import jobs
from investigation import worker as worker_module
from investigation.providers import FakeProvider
from investigation.rag import ingest, load_corpus
from investigation.settings import InvestigationSettings
from investigation.versions import execution_versions
from investigation.worker import Worker
from streaming.cases import reconcile

pytestmark = pytest.mark.integration

PER_MERCHANT, TOTAL, RETRY_AFTER = 2, 3, 30
QUESTION = {"intent": "explain_decision", "question": "Why was this transaction sent to review?"}


@pytest.fixture
def queue():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to run PostgreSQL integration tests")
    suffix = uuid4().hex[:10]
    merchants = [f"queue-a-{suffix}", f"queue-b-{suffix}"]
    keys = {m: uuid4().hex for m in merchants}
    base = Settings(database_url=url, merchant_api_keys=keys, _env_file=None, investigation_queue_max_per_merchant=PER_MERCHANT,
                    investigation_queue_max_total=TOTAL, investigation_queue_retry_after_seconds=RETRY_AFTER)
    migrate(base)
    settings = InvestigationSettings(database_url=url, investigation_provider="fake",
                                     investigation_provider_backoff_seconds=0, _env_file=None)
    db = psycopg.connect(url, autocommit=True, row_factory=dict_row)
    assert db.execute(f"SELECT count(*) AS n FROM investigation_jobs WHERE {jobs.UNFINISHED}").fetchone()["n"] == 0, \
        "the shared-queue limit counts every merchant: risklens_test must have no unfinished jobs from elsewhere"
    ingest(settings, db, load_corpus(Path("rag/corpus")))
    clients, workers = [], []

    def client():
        made = TestClient(create_app(base))
        made.__enter__()
        clients.append(made)
        return made

    api = client()

    def headers(tenant=0, **extra):
        return {"X-API-Key": keys[merchants[tenant]], **extra}

    def make_case(tenant=0):
        now = datetime.now(UTC).replace(microsecond=0)
        for i in range(3):
            api.post("/v1/transactions", headers=headers(tenant, **{"Idempotency-Key": uuid4().hex}), json={
                "external_id": uuid4().hex, "account_id": "acct-q", "amount_minor": 2500 + i, "currency": "USD",
                "merchant_category": "retail", "occurred_at": (now - timedelta(hours=3 - i)).isoformat()})
        decided = api.post("/v1/transactions", headers=headers(tenant, **{"Idempotency-Key": uuid4().hex}), json={
            "external_id": uuid4().hex, "account_id": "acct-q", "amount_minor": 100000, "currency": "USD",
            "merchant_category": "travel", "occurred_at": now.isoformat()}).json()
        reconcile(db, merchants[tenant])
        return str(db.execute("SELECT id FROM review_cases WHERE transaction_id=%s",
                              (decided["transaction_id"],)).fetchone()["id"])

    def investigate(case_id, tenant=0, via=None):
        return (via or api).post(f"/v1/cases/{case_id}/investigations", headers=headers(tenant))

    def ask(case_id, key, tenant=0, body=None, via=None):
        return (via or api).post(f"/v1/cases/{case_id}/questions", json=body or QUESTION,
                                 headers=headers(tenant, **{"Idempotency-Key": key}))

    def worker():
        made = Worker(settings, provider=FakeProvider(), sleep=lambda seconds: None)
        workers.append(made)
        return made

    def drain(job_worker, limit=20):
        for _ in range(limit):
            if job_worker.run_once() is None:
                return

    def count(sql, *params):
        return db.execute(sql, params).fetchone()["n"]

    def jobs_of(tenant=0):
        return count("SELECT count(*) AS n FROM investigation_jobs WHERE merchant_id=%s", merchants[tenant])

    def requested_audits(tenant=0):
        return count("SELECT count(*) AS n FROM audit_records WHERE merchant_id=%s AND event_type IN "
                     "('investigation.requested', 'question.requested')", merchants[tenant])

    yield SimpleNamespace(api=api, client=client, db=db, merchants=merchants, headers=headers, make_case=make_case,
                          investigate=investigate, ask=ask, worker=worker, drain=drain, jobs_of=jobs_of,
                          requested_audits=requested_audits)
    for made in clients:
        made.__exit__(None, None, None)
    for made in workers:
        made.close()
    job_ids = [str(r["id"]) for r in db.execute("SELECT id FROM investigation_jobs WHERE merchant_id = ANY(%s)",
                                                (merchants,)).fetchall()]
    for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
        if db.execute("SELECT to_regclass(%s) AS t", (table,)).fetchone()["t"] is not None:
            db.execute(f"DELETE FROM {table} WHERE thread_id = ANY(%s)", (job_ids,))
    db.execute("DELETE FROM provider_calls WHERE job_id::text = ANY(%s)", (job_ids,))
    for table in ("investigation_jobs", "review_cases", "outbox_events", "audit_records", "transactions", "api_rate_limits"):
        db.execute(f"DELETE FROM {table} WHERE merchant_id = ANY(%s)", (merchants,))
    db.close()


def assert_queue_full(response, scope, limit, unfinished):
    assert response.status_code == 503, response.text
    assert response.headers["Retry-After"] == str(RETRY_AFTER)
    detail = response.json()["detail"]
    assert (detail["code"], detail["scope"], detail["limit"], detail["unfinished"], detail["retry_after_seconds"]) == \
        ("QUEUE_FULL", scope, limit, unfinished, RETRY_AFTER)


def test_both_paths_are_refused_at_the_merchant_limit_without_partial_writes(queue):
    first, second = queue.make_case(), queue.make_case()
    assert queue.investigate(first).status_code == 202
    assert queue.ask(first, "q-1").status_code == 202  # merchant A now has 2 unfinished jobs
    assert_queue_full(queue.investigate(second), "merchant", PER_MERCHANT, 2)
    assert_queue_full(queue.ask(first, "q-2"), "merchant", PER_MERCHANT, 2)
    # No partial job and no misleading "requested" audit entry for the refused submissions.
    assert queue.jobs_of() == 2 and queue.requested_audits() == 2


def test_repeated_requests_return_existing_jobs_while_full(queue):
    case_id = queue.make_case()
    investigation = queue.investigate(case_id)
    question = queue.ask(case_id, "q-dup")
    assert (investigation.status_code, question.status_code) == (202, 202)
    again = queue.investigate(case_id)
    asked_again = queue.ask(case_id, "q-dup")
    assert (again.status_code, again.json()["job_id"]) == (200, investigation.json()["job_id"])
    assert (asked_again.status_code, asked_again.json()["job_id"]) == (200, question.json()["job_id"])
    # A different question under a used key is still a conflict, not "queue full".
    changed = queue.ask(case_id, "q-dup", body={**QUESTION, "question": "Something else entirely?"})
    assert changed.status_code == 409
    assert queue.jobs_of() == 2 and queue.requested_audits() == 2


def test_merchant_b_is_admitted_while_only_merchant_a_is_at_its_limit_then_the_total_applies(queue):
    a1, a2, b1, b2 = queue.make_case(0), queue.make_case(0), queue.make_case(1), queue.make_case(1)
    assert queue.investigate(a1).status_code == 202 and queue.investigate(a2).status_code == 202
    assert_queue_full(queue.ask(a1, "a-more", tenant=0), "merchant", PER_MERCHANT, 2)
    assert queue.investigate(b1, tenant=1).status_code == 202  # shared queue now 3 of 3
    assert_queue_full(queue.investigate(b2, tenant=1), "total", TOTAL, 3)
    assert_queue_full(queue.ask(b1, "b-more", tenant=1), "total", TOTAL, 3)
    assert queue.jobs_of(1) == 1 and queue.requested_audits(1) == 1


def test_concurrent_new_jobs_for_the_last_slot_admit_exactly_one_across_api_processes(queue):
    case_id, other = queue.make_case(), queue.make_case()
    assert queue.investigate(case_id).status_code == 202  # one slot left for merchant A
    apis = [queue.api, queue.client()]  # two app instances, as two API processes would be
    barrier = threading.Barrier(8)

    def submit(i):
        via = apis[i % 2]
        barrier.wait()  # all eight start together
        return queue.investigate(other, via=via) if i == 0 else queue.ask(case_id, f"race-{i}", via=via)

    with ThreadPoolExecutor(8) as pool:
        responses = list(pool.map(submit, range(8)))
    codes = sorted(r.status_code for r in responses)
    assert codes == [202] + [503] * 7, [r.text for r in responses]
    assert all(r.json()["detail"]["code"] == "QUEUE_FULL" for r in responses if r.status_code == 503)
    assert queue.jobs_of() == 2 and queue.requested_audits() == 2


def test_reads_ingestion_and_the_worker_keep_working_while_full_and_new_jobs_are_admitted_after_draining(queue):
    first, second, third = queue.make_case(), queue.make_case(), queue.make_case()
    job = queue.investigate(first).json()
    assert queue.ask(first, "q-1").status_code == 202
    assert_queue_full(queue.investigate(second), "merchant", PER_MERCHANT, 2)
    # Reads and transaction ingestion are not blocked by a full queue.
    assert queue.api.get(f"/v1/cases/{first}", headers=queue.headers()).status_code == 200
    assert queue.api.get(f"/v1/cases/{first}/investigations/{job['job_id']}", headers=queue.headers()).status_code == 200
    assert queue.api.post("/v1/transactions", headers=queue.headers(**{"Idempotency-Key": uuid4().hex}), json={
        "external_id": uuid4().hex, "account_id": "acct-q2", "amount_minor": 1200, "currency": "USD",
        "merchant_category": "retail", "occurred_at": datetime.now(UTC).isoformat()}).status_code == 201
    # A running job still counts (here claimed by a worker that has not finished it).
    claimed = jobs.claim(queue.db, "test-holder", 60, execution_versions())
    assert claimed["status"] == "running"
    assert_queue_full(queue.investigate(second), "merchant", PER_MERCHANT, 2)
    queue.db.execute("UPDATE investigation_jobs SET status='queued', lease_owner=NULL, lease_expires_at=NULL, "
                     "attempts=0 WHERE id=%s", (str(claimed["id"]),))  # hand it back for the real worker
    # The worker drains the full queue; capacity returns as jobs finish.
    queue.drain(queue.worker())
    statuses = {r["status"] for r in queue.db.execute("SELECT status FROM investigation_jobs WHERE merchant_id=%s",
                                                      (queue.merchants[0],)).fetchall()}
    assert statuses <= set(jobs.TERMINAL)
    assert queue.investigate(second).status_code == 202 and queue.investigate(third).status_code == 202


def test_operator_cancellation_releases_the_slot_of_a_job_waiting_for_an_incompatible_worker(queue, monkeypatch):
    from investigation import admin

    first, second, third = queue.make_case(), queue.make_case(), queue.make_case()
    stuck = queue.investigate(first).json()
    assert queue.investigate(second).status_code == 202
    # A stale worker (other agent version) refuses both: they stay queued, marked VERSION_MISMATCH, and still count.
    stale_versions = {**execution_versions(), "agent_version": "react-agent-v0-stale"}
    monkeypatch.setattr(worker_module, "execution_versions", lambda *_: dict(stale_versions))
    stale = queue.worker()
    for _ in range(3):
        stale.run_once()
    monkeypatch.undo()
    row = queue.db.execute("SELECT status, waiting_reason FROM investigation_jobs WHERE id=%s",
                           (stuck["job_id"],)).fetchone()
    assert (row["status"], row["waiting_reason"]) == ("queued", "VERSION_MISMATCH")
    assert_queue_full(queue.investigate(third), "merchant", PER_MERCHANT, 2)

    settings = InvestigationSettings(database_url=os.environ["TEST_DATABASE_URL"], _env_file=None)
    assert admin.main(["cancel", "--job", stuck["job_id"], "--note", "stale worker retired", "--operator", "test"],
                      settings=settings) == 0
    cancelled = queue.db.execute("SELECT status, status_reason FROM investigation_jobs WHERE id=%s",
                                 (stuck["job_id"],)).fetchone()
    assert (cancelled["status"], cancelled["status_reason"]) == ("failed", jobs.OPERATOR_CANCELLED)
    admitted = queue.investigate(third)
    assert admitted.status_code == 202  # the cancelled job's slot is free again
    assert_queue_full(queue.ask(third, "one-more"), "merchant", PER_MERCHANT, 2)

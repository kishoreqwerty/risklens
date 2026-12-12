"""Monitoring (Phase 6): bounded labels, what each metric counts, and scrape-time database gauges."""

import os
import re
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.database import migrate
from app.main import create_app
from app.settings import Settings
from investigation.versions import execution_versions
from observability import metrics as obs
from streaming.cases import reconcile

UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)


def sample(name, labels=None):
    return REGISTRY.get_sample_value(name, labels or {}) or 0.0


def all_label_values():
    return {value for metric in REGISTRY.collect() if metric.name.startswith("risklens_")
            for s in metric.samples for value in s.labels.values()}


@pytest.fixture
def api():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to run PostgreSQL integration tests")
    suffix = uuid4().hex[:10]
    merchants = [f"metrics-a-{suffix}"]
    keys = {m: uuid4().hex for m in merchants}
    settings = Settings(database_url=url, merchant_api_keys=keys, _env_file=None)
    migrate(settings)
    db = psycopg.connect(url, autocommit=True, row_factory=dict_row)
    client = TestClient(create_app(settings))
    client.__enter__()
    yield SimpleNamespace(client=client, db=db, merchant=merchants[0], key=keys[merchants[0]], url=url)
    client.__exit__(None, None, None)
    for table in ("investigation_jobs", "review_cases", "outbox_events", "audit_records", "transactions"):
        db.execute(f"DELETE FROM {table} WHERE merchant_id = %s", (merchants[0],))
    db.close()


def body(amount=2500, account="acct-metrics"):
    from datetime import UTC, datetime

    return {"external_id": uuid4().hex, "account_id": account, "amount_minor": amount, "currency": "USD",
            "merchant_category": "retail", "occurred_at": datetime.now(UTC).isoformat()}


def post(api, amount=2500, key=None, payload=None):
    return api.client.post("/v1/transactions", json=payload or body(amount),
                           headers={"X-API-Key": api.key, "Idempotency-Key": key or uuid4().hex})


def test_requests_are_labelled_by_route_template_never_by_ids(api):
    case_path = "/v1/cases/{case_id}"
    before = sample("risklens_http_requests_total", {"method": "GET", "route": case_path, "status_class": "4xx"})
    missing = str(uuid4())
    api.client.get(f"/v1/cases/{missing}", headers={"X-API-Key": api.key})
    assert sample("risklens_http_requests_total", {"method": "GET", "route": case_path, "status_class": "4xx"}) == before + 1
    api.client.get("/no/such/path")
    assert sample("risklens_http_requests_total", {"method": "GET", "route": "unmatched", "status_class": "4xx"}) >= 1
    decided = post(api, 100000).json()
    values = all_label_values()
    assert missing not in values and decided["transaction_id"] not in values
    assert api.merchant not in values and "acct-metrics" not in values and api.key not in values
    assert not [v for v in values if UUID.search(v)]


def test_decisions_count_new_decisions_but_not_replays(api):
    labels = {"decision": "allow", "model_status": "unavailable", "fallback_reason": "MODEL_NOT_CONFIGURED"}
    before = sample("risklens_decisions_total", labels)
    key, payload = uuid4().hex, body()
    assert post(api, key=key, payload=payload).status_code == 201
    assert post(api, key=key, payload=payload).status_code == 200  # idempotent replay of a stored decision
    assert sample("risklens_decisions_total", labels) == before + 1


def collect(url):
    collector = obs.DatabaseCollector(lambda: psycopg.connect(url, row_factory=dict_row), execution_versions())
    return {f.name: {tuple(s.labels.items()): s.value for s in f.samples} for f in collector.collect()}


def test_database_gauges_report_backlog_and_waiting_version_mismatches(api):
    post(api, 100000)
    reconcile(api.db, api.merchant)
    before = collect(api.url)
    assert before["risklens_metrics_database_up"][()] == 1
    pending = before["risklens_outbox_pending_events"][(("event_type", "transaction.decided"),)]
    assert pending >= 1
    case = api.db.execute("SELECT id, transaction_id FROM review_cases WHERE merchant_id=%s", (api.merchant,)).fetchone()
    stale = {"agent_version": "react-agent-v1", "prompt_version": "investigation-prompt-v1", "tool_schema_version": "tools-v1"}
    api.db.execute("INSERT INTO investigation_jobs (id, merchant_id, case_id, transaction_id, kind, dedup_key, "
                   "request_hash, requested_versions) VALUES (%s,%s,%s,%s,'investigation',%s,'h',%s)",
                   (str(uuid4()), api.merchant, case["id"], case["transaction_id"], uuid4().hex, Jsonb(stale)))
    after = collect(api.url)
    waiting = (("state", "waiting"),)
    assert after["risklens_investigation_version_mismatch_jobs"][waiting] == \
        before["risklens_investigation_version_mismatch_jobs"][waiting] + 1
    assert after["risklens_investigation_queue_oldest_age_seconds"][(("kind", "investigation"),)] >= 0
    for name, series in after.items():  # bounded labels only
        for labels in series:
            assert not [v for _, v in labels if UUID.search(v) or v == api.merchant], (name, labels)


def test_fake_provider_tokens_are_estimates_and_never_live():
    before = sample("risklens_provider_tokens_total", {"provider_class": "fake", "direction": "input", "basis": "estimated"})
    obs.record_provider_call("fake", False, "ok", 12.0, 100, 20)
    assert sample("risklens_provider_tokens_total",
                  {"provider_class": "fake", "direction": "input", "basis": "estimated"}) == before + 100
    assert sample("risklens_provider_tokens_total", {"provider_class": "fake", "direction": "input", "basis": "reported"}) == 0


def test_ledger_gauges_show_charges_by_basis():
    status = {"charged_by_basis": {"reported_usage": 10, "conservative_charges": 5, "historical_carryover": 38851},
              "reserved_tokens": 0, "limit": 85000, "remaining": 46134, "unsettled_calls": 0}
    families = {f.name: f for f in obs.LedgerCollector(SimpleNamespace(status=lambda: status)).collect()}
    charged = {s.labels["basis"]: s.value for s in families["risklens_live_ledger_charged_tokens"].samples}
    assert charged == {"reported_usage": 10, "conservative_charges": 5, "historical_carryover": 38851}
    assert families["risklens_live_ledger_remaining_tokens"].samples[0].value == 46134

    def broken():
        raise psycopg.OperationalError("down")
    down = {f.name: f for f in obs.LedgerCollector(SimpleNamespace(status=broken)).collect()}
    assert down["risklens_live_ledger_up"].samples[0].value == 0


def test_consumer_lag_sums_unread_messages_per_partition():
    tp = lambda partition, offset: SimpleNamespace(topic="t", partition=partition, offset=offset)
    # p0: position 5; p1: no position, committed 8; p2: no position, nothing committed (low watermark 3).
    partitions = [tp(0, 5), tp(1, -1001), tp(2, -1001)]
    watermarks = iter([(0, 9), (0, 10), (3, 10)])
    calls = []

    def watermark(tp, cached):
        calls.append(cached)
        return next(watermarks)

    consumer = SimpleNamespace(assignment=lambda: partitions, position=lambda tps: tps,
                               committed=lambda tps, timeout: [tp(0, 5), tp(1, 8), tp(2, -1001)],
                               get_watermark_offsets=watermark)
    assert obs.consumer_lag(consumer) == (9 - 5) + (10 - 8) + (10 - 3)
    assert calls == [True, True, True]  # cached: never a broker request on the consumer's connection
    unknown = SimpleNamespace(assignment=lambda: partitions[:1], position=lambda tps: tps,
                              get_watermark_offsets=lambda tp, cached: (-1001, -1001))
    assert obs.consumer_lag(unknown) == 0  # not fetched yet: skipped, not counted
    assert obs.consumer_lag(SimpleNamespace(assignment=list)) is None


def test_unknown_values_are_bucketed():
    assert obs.code("PROVIDER_TIMEOUT") == "PROVIDER_TIMEOUT"
    assert obs.code("merchant-a acct-1") == "other"
    assert obs.bounded("weird", obs.EVENT_TYPES) == "other"
    assert obs.provider_class("openai", True) == "live" and obs.provider_class("fake", False) == "fake"


def test_consumer_labels_match_the_consumer_names_in_code():
    from streaming import cases, features

    assert {cases.CONSUMER, features.CONSUMER} == set(obs.CONSUMERS)

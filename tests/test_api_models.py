"""PostgreSQL integration tests for model scoring through the transaction API."""

import hashlib
import json
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from app.database import connect, migrate
from app.features import NUMERIC_FEATURES
from app.main import create_app
from app.schemas import TransactionInput
from app.settings import Settings

pytestmark = pytest.mark.integration
TABLES = ["outbox_events", "audit_records", "transactions"]


@pytest.fixture
def api(model_bundles):
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to run PostgreSQL integration tests")
    suffix = uuid4().hex
    merchants = [f"model-a-{suffix}", f"model-b-{suffix}"]
    keys = {merchant: uuid4().hex for merchant in merchants}
    base = Settings(database_url=url, merchant_api_keys=keys, _env_file=None)
    migrate(base)
    clients = []

    def make(**overrides):
        options = {"model_bundle_path": model_bundles["v1"], **overrides}
        settings = Settings(database_url=url, merchant_api_keys=keys, _env_file=None, **options)
        client = TestClient(create_app(settings))
        client.__enter__()
        clients.append(client)
        return client

    def post(client, payload, key=None, tenant=0):
        headers = {"X-API-Key": keys[merchants[tenant]], "Idempotency-Key": key or payload["external_id"]}
        return client.post("/v1/transactions", json=payload, headers=headers)

    def count(table, tenant=0):
        with connect(base) as connection:
            return connection.execute(
                f"SELECT count(*) AS n FROM {table} WHERE merchant_id=%s", (merchants[tenant],)
            ).fetchone()["n"]

    def event(transaction_id):
        with connect(base) as connection:
            return connection.execute(
                "SELECT schema_version, payload FROM outbox_events WHERE transaction_id=%s", (transaction_id,)
            ).fetchall()

    yield SimpleNamespace(make=make, post=post, count=count, event=event, base=base, merchants=merchants,
                          keys=keys, bundles=model_bundles)
    for client in clients:
        client.__exit__(None, None, None)
    with connect(base) as connection:
        for table in TABLES:
            # Table names come only from this fixed internal list.
            connection.execute(f"DELETE FROM {table} WHERE merchant_id = ANY(%s)", (merchants,))


def transaction(amount=2500, account=None, occurred_at=None, currency="USD", category="retail"):
    return {
        "external_id": uuid4().hex,
        "account_id": account or f"acct-{uuid4().hex[:8]}",
        "amount_minor": amount,
        "currency": currency,
        "merchant_category": category,
        "occurred_at": (occurred_at or datetime.now(UTC)).isoformat(),
    }


def insert_row(api, request, decision, tenant=0, key=None, event=None):
    """Write a row directly, as an earlier release or a corrupted record would have."""
    canonical = json.dumps(request, sort_keys=True, separators=(",", ":"))
    with connect(api.base) as connection:
        connection.execute(
            "INSERT INTO transactions (id, merchant_id, external_id, idempotency_key, request_hash, request, "
            "decision, account_id, occurred_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (decision["transaction_id"], api.merchants[tenant], request["external_id"], key or request["external_id"],
             hashlib.sha256(canonical.encode()).hexdigest(), Jsonb(request), Jsonb(decision), request["account_id"],
             request["occurred_at"]),
        )
        if event is not None:
            connection.execute(
                "INSERT INTO outbox_events (id,merchant_id,transaction_id,event_type,schema_version,payload) "
                "VALUES (%s,%s,%s,%s,%s,%s)",
                (event["event_id"], api.merchants[tenant], decision["transaction_id"], "transaction.decided", 1,
                 Jsonb(event)),
            )


def test_scoring_escalates_only_allowed_transactions(api):
    client = api.make()
    low = api.post(client, transaction(2500))
    assert low.status_code == 201
    body = low.json()
    assessment = body["model_assessment"]
    assert body["decision"] == "allow" and body["reason_codes"] == ["NO_RULE_TRIGGERED"]
    assert assessment["status"] == "scored"
    assert assessment["model_version"] == "test-model-v1"
    assert assessment["feature_schema_version"] == "txn-features-v1"
    assert datetime.fromisoformat(assessment["feature_as_of"]).tzinfo is not None
    assert 0 <= assessment["fraud_probability"] < 0.5
    assert assessment["fraud_review_threshold"] == 0.5
    assert isinstance(assessment["anomaly_score"], float)
    assert assessment["anomaly_policy_enabled"] is False
    assert assessment["fallback_reason"] is None
    # All Phase 1 fields keep their meaning.
    assert {"transaction_id", "external_id", "decision", "action_mode", "reason_codes", "rules_version",
            "rules_digest", "created_at"} <= body.keys()

    high = api.post(client, transaction(90000)).json()  # below the 100000 rule review threshold
    assert high["decision"] == "review" and high["reason_codes"] == ["MODEL_FRAUD_SCORE_REVIEW"]
    assert high["model_assessment"]["fraud_probability"] >= 0.5

    rule_review = api.post(client, transaction(100000)).json()
    assert rule_review["decision"] == "review" and rule_review["reason_codes"] == ["AMOUNT_REVIEW_THRESHOLD"]
    rule_block = api.post(client, transaction(500000)).json()
    assert rule_block["decision"] == "block" and rule_block["reason_codes"] == ["AMOUNT_BLOCK_THRESHOLD"]
    assert rule_block["model_assessment"]["status"] == "scored"

    stored = client.get("/v1/transactions/" + high["transaction_id"], headers={"X-API-Key": api.keys[api.merchants[0]]})
    assert stored.json() == high


def assert_rule_only(response, status, reason, decision="allow"):
    body = response.json()
    assessment = body["model_assessment"]
    assert body["decision"] == decision
    assert assessment["status"] == status
    assert assessment["fallback_reason"] == reason
    # Missing scores are null, never zero.
    assert assessment["fraud_probability"] is None and assessment["anomaly_score"] is None
    return assessment


def test_model_unavailable_uses_rule_only_fallback(api, tmp_path):
    unconfigured = api.make(model_bundle_path=None)
    assessment = assert_rule_only(api.post(unconfigured, transaction(90000)), "unavailable", "MODEL_NOT_CONFIGURED")
    assert assessment["model_version"] is None

    broken = shutil.copytree(api.bundles["v1"], tmp_path / "broken")
    (broken / "isolation_forest.joblib").write_bytes(b"tampered")
    failed = api.make(model_bundle_path=broken)
    assert_rule_only(api.post(failed, transaction(90000)), "unavailable", "MODEL_LOAD_FAILED")
    with pytest.raises(ValueError, match="Checksum"):
        api.make(model_bundle_path=broken, model_required=True)


def test_stale_features_use_rule_only_fallback(api):
    client = api.make()
    future = datetime.now(UTC) + timedelta(hours=1)
    response = api.post(client, transaction(90000, occurred_at=future))
    assessment = assert_rule_only(response, "stale_features", "FEATURE_SNAPSHOT_BEHIND_EVENT")
    assert assessment["model_version"] == "test-model-v1" and assessment["feature_as_of"] is not None
    [(version, payload)] = [(row["schema_version"], row["payload"]) for row in api.event(response.json()["transaction_id"])]
    assert version == 2 and payload["model_features"] is None


def test_invalid_features_use_rule_only_fallback(api):
    client = api.make(model_history_max_rows=2)
    assert_rule_only(api.post(client, transaction(currency="EUR")), "invalid_features",
                     "CURRENCY_NOT_IN_FEATURE_CONTRACT", decision="review")

    # Categories absent from training (e.g. the simulator's demo_retail) are not scored.
    assert_rule_only(api.post(client, transaction(90000, category="demo_retail")), "invalid_features",
                     "CATEGORY_NOT_IN_TRAINING_VOCABULARY")

    now = datetime.now(UTC)
    for minutes in (30, 20, 10):
        assert api.post(client, transaction(account="busy", occurred_at=now - timedelta(minutes=minutes))).status_code == 201
    assert_rule_only(api.post(client, transaction(90000, account="busy", occurred_at=now)), "invalid_features",
                     "HISTORY_LIMIT_EXCEEDED")

    corrupt = transaction(account="corrupt", occurred_at=now - timedelta(minutes=5))
    corrupt_stored = dict(corrupt, amount_minor="not-a-number")
    insert_row(api, corrupt_stored, {"transaction_id": str(uuid4())})
    assert_rule_only(api.post(client, transaction(90000, account="corrupt", occurred_at=now)), "invalid_features",
                     "HISTORY_ROW_INVALID")


def test_anomaly_score_is_shadow_only(api):
    shadow = api.make(model_anomaly_review_threshold=-1e9)  # every transaction counts as anomalous
    body = api.post(shadow, transaction(2500)).json()
    assert body["decision"] == "allow" and body["reason_codes"] == ["NO_RULE_TRIGGERED"]
    assert body["model_assessment"]["anomaly_score"] is not None
    assert body["model_assessment"]["anomaly_policy_enabled"] is False

    # Not the default and not to be enabled yet; shown to prove the flag is the only switch.
    enabled = api.make(model_anomaly_review_threshold=-1e9, model_anomaly_policy_enabled=True)
    body = api.post(enabled, transaction(2500)).json()
    assert body["decision"] == "review" and body["reason_codes"] == ["ANOMALY_ONLY_REVIEW"]
    assert body["model_assessment"]["anomaly_policy_enabled"] is True


def test_retry_after_model_change_returns_original_decision(api):
    first_client = api.make()
    payload = transaction(90000)
    first = api.post(first_client, payload)
    assert first.status_code == 201

    second_client = api.make(model_bundle_path=api.bundles["v2"], model_fraud_review_threshold=0.99)
    retry = api.post(second_client, payload)
    assert retry.status_code == 200 and retry.headers["Idempotency-Replayed"] == "true"
    assert retry.json() == first.json()
    assert retry.json()["model_assessment"]["model_version"] == "test-model-v1"
    assert [api.count(table) for table in TABLES] == [1, 1, 1]
    assert api.post(second_client, transaction(2500)).json()["model_assessment"]["model_version"] == "test-model-v2"


def test_stored_decision_without_assessment_is_preserved(api):
    client = api.make()
    request = TransactionInput(**transaction(2500)).model_dump(mode="json")
    legacy = {
        "transaction_id": str(uuid4()),
        "external_id": request["external_id"],
        "decision": "allow",
        "action_mode": "simulated",
        "reason_codes": ["NO_RULE_TRIGGERED"],
        "rules_version": "demo-rules-v1",
        "rules_digest": "legacy-digest",
        "created_at": "2026-11-01T00:00:00Z",
    }
    legacy_event = {"event_id": str(uuid4()), "schema_version": 1, "event_type": "transaction.decided",
                    "merchant_id": api.merchants[0], "account_id": request["account_id"],
                    "transaction": request, "decision": legacy}
    insert_row(api, request, legacy, event=legacy_event)

    headers = {"X-API-Key": api.keys[api.merchants[0]]}
    stored = client.get("/v1/transactions/" + legacy["transaction_id"], headers=headers).json()
    assert stored["model_assessment"] is None
    assert {key: stored[key] for key in legacy} == {**legacy, "created_at": stored["created_at"]}

    retry = api.post(client, request)
    assert retry.status_code == 200
    assert retry.json()["model_assessment"] is None and retry.json()["transaction_id"] == legacy["transaction_id"]
    [row] = api.event(legacy["transaction_id"])
    assert row["schema_version"] == 1 and row["payload"] == legacy_event


def test_version_2_event_uses_prior_information_only(api):
    client = api.make()
    now = datetime.now(UTC).replace(microsecond=0)
    account = "history"
    later = api.post(client, transaction(account=account, occurred_at=now - timedelta(minutes=90)))
    earlier = api.post(client, transaction(account=account, occurred_at=now - timedelta(hours=2)))
    same_second = api.post(client, transaction(account=account, occurred_at=now - timedelta(hours=2)))
    other_tenant = api.post(client, transaction(account=account, occurred_at=now - timedelta(minutes=30)), tenant=1)
    current = api.post(client, transaction(account=account, occurred_at=now))
    assert all(r.status_code == 201 for r in (later, earlier, same_second, other_tenant, current))

    def features(response):
        [row] = api.event(response.json()["transaction_id"])
        assert row["schema_version"] == 2 and row["payload"]["schema_version"] == 2
        assert row["payload"]["decision"] == response.json()
        assert set(row["payload"]["model_features"]) == set(NUMERIC_FEATURES)  # JSONB does not keep key order
        return row["payload"]["model_features"]

    # Submitted after a later-occurring transaction, but only earlier events count.
    assert features(earlier)["prior_count_30d"] == 0
    assert features(same_second)["prior_count_30d"] == 0  # same second is not history
    assert features(later)["prior_count_30d"] == 0  # its prior rows did not exist when it was decided
    assert features(other_tenant)["prior_count_30d"] == 0  # other merchants' rows never count
    current_features = features(current)
    assert current_features["prior_count_24h"] == 3 and current_features["prior_count_1h"] == 0

    with connect(api.base) as connection:
        audit = connection.execute(
            "SELECT payload FROM audit_records WHERE transaction_id=%s", (current.json()["transaction_id"],)
        ).fetchall()
    assert [row["payload"] for row in audit] == [current.json()]
    assert [api.count(table) for table in TABLES] == [4, 4, 4]
    assert [api.count(table, tenant=1) for table in TABLES] == [1, 1, 1]


def test_model_writes_roll_back_together(api, monkeypatch):
    from app import main

    client = api.make()
    real_connect = main.connect

    class FailingConnection:
        def __enter__(self):
            self.connection = real_connect(api.base)
            self.connection.__enter__()
            return self

        def __exit__(self, *args):
            return self.connection.__exit__(*args)

        def execute(self, query, *args):
            if "INSERT INTO outbox_events" in query:
                raise RuntimeError("injected outbox write failure")
            return self.connection.execute(query, *args)

    monkeypatch.setattr(main, "connect", lambda settings: FailingConnection())
    with pytest.raises(RuntimeError, match="injected"):
        api.post(client, transaction(90000))
    assert [api.count(table) for table in TABLES] == [0, 0, 0]


def test_concurrent_retries_with_model(api):
    client = api.make()
    for _ in range(5):
        payload = transaction(90000)

        def send(_, body=payload):
            return api.post(client, body)

        with ThreadPoolExecutor(max_workers=8) as executor:
            responses = list(executor.map(send, range(8)))
        assert sorted(response.status_code for response in responses) == [200] * 7 + [201]
        assert len({json.dumps(response.json(), sort_keys=True) for response in responses}) == 1
    assert [api.count(table) for table in TABLES] == [5, 5, 5]

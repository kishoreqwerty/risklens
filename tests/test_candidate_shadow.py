"""Candidate (shadow) model scoring (Phase 7), against real PostgreSQL.

The serving bundle (test-model-v1, label boundary 50,000) decides; a candidate is scored on the same decision-time
features and recorded in transactions.candidate_assessment, never in the decision. A candidate trained with a
90,000 boundary disagrees with the serving model at 75,000, which is below the 100,000 rule threshold, so the
model alone decides there.
"""

import json
import os
import shutil
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.database import connect, migrate
from app.main import create_app
from app.scoring import features_sha256
from app.settings import Settings

pytestmark = pytest.mark.integration
TABLES = ("outbox_events", "audit_records", "transactions")


@pytest.fixture(scope="module")
def boundary90(tmp_path_factory, model_bundles):
    from conftest import make_bundle

    return make_bundle(tmp_path_factory.mktemp("cand") / "b90", "test-model-b90", seed=1, label_minor=90000)


@pytest.fixture
def shadow(model_bundles):
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to run PostgreSQL integration tests")
    merchant = f"shadow-{uuid4().hex[:10]}"
    keys = {merchant: uuid4().hex}
    base = Settings(database_url=url, merchant_api_keys=keys, _env_file=None)
    migrate(base)
    clients = []

    def make(candidate=None, serving="v1", **overrides):
        settings = base.model_copy(update={"model_bundle_path": model_bundles[serving] if serving else None,
                                           "model_candidate_bundle_path": candidate, **overrides})
        client = TestClient(create_app(settings))
        client.__enter__()
        clients.append(client)
        return client

    def post(client, body, key=None):
        return client.post("/v1/transactions", json=body,
                           headers={"X-API-Key": keys[merchant], "Idempotency-Key": key or uuid4().hex})

    def stored(transaction_id):
        with connect(base) as connection:
            return connection.execute(
                "SELECT t.decision, t.candidate_assessment AS candidate, o.payload->'model_features' AS features "
                "FROM transactions t JOIN outbox_events o ON o.transaction_id = t.id WHERE t.id = %s",
                (transaction_id,)).fetchone()

    yield SimpleNamespace(make=make, post=post, stored=stored)
    for client in clients:
        client.__exit__(None, None, None)
    with connect(base) as connection:
        for table in (*TABLES, "api_rate_limits"):
            connection.execute(f"DELETE FROM {table} WHERE merchant_id = %s", (merchant,))


def txn(amount, occurred_at=None, category="retail"):
    return {"external_id": uuid4().hex, "account_id": f"acct-{uuid4().hex[:8]}", "amount_minor": amount,
            "currency": "USD", "merchant_category": category,
            "occurred_at": (occurred_at or datetime.now(UTC)).isoformat()}


def test_disabled_by_default_records_nothing(shadow):
    client = shadow.make()
    assert client.get("/health/model").json()["candidate"] is None
    decided = shadow.post(client, txn(75_000)).json()
    assert shadow.stored(decided["transaction_id"])["candidate"] is None


def test_candidate_scores_the_same_snapshot_and_cannot_change_the_decision(shadow, boundary90):
    client = shadow.make(candidate=boundary90)
    health = client.get("/health/model").json()
    assert (health["model_version"], health["candidate"]["status"], health["candidate"]["model_version"]) == \
        ("test-model-v1", "loaded", "test-model-b90")
    decided = shadow.post(client, txn(75_000)).json()
    served = decided["model_assessment"]
    row = shadow.stored(decided["transaction_id"])
    c = row["candidate"]
    # The serving model decides: above its 0.5 threshold -> review. The candidate is below its 0.5 threshold.
    assert served["model_version"] == "test-model-v1" and served["fraud_probability"] >= 0.5
    assert decided["decision"] == "review" and decided["reason_codes"] == ["MODEL_FRAUD_SCORE_REVIEW"]
    assert c["status"] == "scored" and c["model_version"] == "test-model-b90" and c["fraud_probability"] < 0.5
    assert (c["would_decide"], c["agrees"], c["serving_decision"]) == ("allow", False, "review")
    # Same decision-time snapshot: identical feature fingerprint and feature_as_of.
    assert c["features_sha256"] == features_sha256(row["features"])
    assert c["feature_as_of"] == served["feature_as_of"].replace("Z", "+00:00")
    assert "candidate" not in json.dumps(decided) and row["decision"] == decided  # never part of the decision
    assert c["latency_ms"] >= 0


def test_decision_is_identical_with_and_without_a_candidate(shadow, boundary90):
    occurred = datetime.now(UTC)
    without = shadow.post(shadow.make(), txn(75_000, occurred)).json()
    with_candidate = shadow.post(shadow.make(candidate=boundary90), txn(75_000, occurred)).json()
    keep = ("decision", "reason_codes", "rules_version", "rules_digest")
    assert {k: without[k] for k in keep} == {k: with_candidate[k] for k in keep}
    a, b = without["model_assessment"], with_candidate["model_assessment"]
    assert (a["model_version"], a["fraud_probability"], a["anomaly_score"], a["anomaly_policy_enabled"]) == \
        (b["model_version"], b["fraud_probability"], b["anomaly_score"], b["anomaly_policy_enabled"])


def test_rules_still_decide_and_the_candidate_agrees_on_rule_reviews(shadow, boundary90):
    decided = shadow.post(shadow.make(candidate=boundary90), txn(150_000)).json()
    assert decided["decision"] == "review" and decided["reason_codes"] == ["AMOUNT_REVIEW_THRESHOLD"]
    c = shadow.stored(decided["transaction_id"])["candidate"]
    assert c["status"] == "scored" and (c["would_decide"], c["agrees"]) == ("review", True)


def test_invalid_candidate_bundle_is_isolated_and_visible(shadow, model_bundles, tmp_path):
    broken = tmp_path / "broken"
    shutil.copytree(model_bundles["v2"], broken)
    with open(broken / "xgboost.json", "ab") as handle:
        handle.write(b" ")
    client = shadow.make(candidate=broken, model_required=True)  # MODEL_REQUIRED applies to serving only
    candidate = client.get("/health/model").json()["candidate"]
    assert candidate["status"] == "unavailable" and candidate["reason"] == "CANDIDATE_LOAD_FAILED"
    assert "Checksum mismatch" in candidate["error"]
    decided = shadow.post(client, txn(75_000)).json()
    assert decided["model_assessment"]["status"] == "scored"
    assert decided["model_assessment"]["model_version"] == "test-model-v1" and decided["decision"] == "review"
    stored = shadow.stored(decided["transaction_id"])
    assert stored["decision"] == decided
    assert (stored["candidate"]["status"], stored["candidate"]["reason"]) == ("unavailable", "CANDIDATE_LOAD_FAILED")
    assert client.get("/health/model").json()["candidate"]["counts"]["unavailable"] == 1


def test_candidate_scoring_failure_is_isolated_and_visible(shadow, boundary90, monkeypatch):
    client = shadow.make(candidate=boundary90)
    candidate = client.app.state.models.candidate

    def explode(matrix):
        raise RuntimeError("simulated candidate inference failure")

    monkeypatch.setattr(candidate.bundle, "fraud_probability", explode)
    decided = shadow.post(client, txn(75_000)).json()
    assert decided["model_assessment"]["status"] == "scored" and decided["decision"] == "review"
    c = shadow.stored(decided["transaction_id"])["candidate"]
    assert (c["status"], c["reason"]) == ("error", "CANDIDATE_SCORING_ERROR") and "simulated" in c["error"]
    assert c["fraud_probability"] is None and "would_decide" not in c
    health = client.get("/health/model").json()["candidate"]
    assert health["counts"]["error"] == 1 and "simulated candidate inference failure" in health["last_error"]


def test_replay_returns_the_original_result_after_the_candidate_changed(shadow, boundary90, model_bundles):
    body, key = txn(75_000), "replay-key"
    first = shadow.post(shadow.make(candidate=boundary90), body, key)
    replayed = shadow.post(shadow.make(candidate=model_bundles["v2"]), body, key)
    assert first.status_code == 201 and replayed.status_code == 200
    assert replayed.json() == first.json() and replayed.headers["Idempotency-Replayed"] == "true"
    assert shadow.stored(first.json()["transaction_id"])["candidate"]["model_version"] == "test-model-b90"


def test_candidate_is_not_scored_without_a_serving_snapshot(shadow, boundary90):
    rules_only = shadow.post(shadow.make(candidate=boundary90, serving=None), txn(75_000)).json()
    c = shadow.stored(rules_only["transaction_id"])["candidate"]
    assert rules_only["model_assessment"]["status"] == "unavailable"
    assert (c["status"], c["reason"]) == ("not_scored", "MODEL_NOT_CONFIGURED")
    unseen = shadow.post(shadow.make(candidate=boundary90), txn(75_000, category="groceries")).json()
    assert shadow.stored(unseen["transaction_id"])["candidate"]["status"] == "not_scored"

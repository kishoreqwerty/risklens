import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.database import connect, migrate
from app.main import create_app
from app.settings import Settings

pytestmark = pytest.mark.integration


@pytest.fixture
def environment():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to run PostgreSQL integration tests")
    suffix = uuid4().hex
    merchants = [f"test-a-{suffix}", f"test-b-{suffix}"]
    keys = {merchant: uuid4().hex for merchant in merchants}
    settings = Settings(database_url=url, merchant_api_keys=keys, _env_file=None)
    migrate(settings)
    with TestClient(create_app(settings)) as client:
        yield settings, client, merchants, keys
    with connect(settings) as connection:
        for table in ["outbox_events", "audit_records", "transactions"]:
            # Table names come only from this fixed internal list.
            connection.execute(f"DELETE FROM {table} WHERE merchant_id = ANY(%s)", (merchants,))


@pytest.fixture
def payload():
    return {
        "external_id": uuid4().hex,
        "account_id": "account-one",
        "amount_minor": 2500,
        "currency": "USD",
        "merchant_category": "retail",
        "occurred_at": datetime.now(UTC).isoformat(),
    }


def headers(environment, key="request-one", tenant=0):
    _, _, merchants, keys = environment
    return {"X-API-Key": keys[merchants[tenant]], "Idempotency-Key": key}


def test_roundtrip_and_replay(environment, payload):
    _, client, _, _ = environment
    first = client.post("/v1/transactions", json=payload, headers=headers(environment))
    repeated = client.post("/v1/transactions", json=payload, headers=headers(environment))
    assert first.status_code == 201
    assert repeated.status_code == 200
    assert repeated.json() == first.json()
    assert repeated.headers["Idempotency-Replayed"] == "true"
    result = client.get("/v1/transactions/" + first.json()["transaction_id"], headers=headers(environment))
    assert result.json() == first.json()


def test_conflicting_reuse(environment, payload):
    _, client, _, _ = environment
    assert client.post("/v1/transactions", json=payload, headers=headers(environment)).status_code == 201
    payload["amount_minor"] += 1
    assert client.post("/v1/transactions", json=payload, headers=headers(environment)).status_code == 409


def test_external_id_conflict(environment, payload):
    _, client, _, _ = environment
    assert client.post("/v1/transactions", json=payload, headers=headers(environment)).status_code == 201
    assert (
        client.post("/v1/transactions", json=payload, headers=headers(environment, key="another")).status_code
        == 409
    )


def test_tenant_isolation(environment, payload):
    _, client, _, _ = environment
    first = client.post("/v1/transactions", json=payload, headers=headers(environment)).json()
    assert (
        client.get(
            "/v1/transactions/" + first["transaction_id"], headers=headers(environment, tenant=1)
        ).status_code
        == 404
    )
    assert client.get("/v1/transactions", headers=headers(environment, tenant=1)).json() == []
    assert (
        client.post("/v1/transactions", json=payload, headers=headers(environment, tenant=1)).status_code
        == 201
    )


def test_concurrent_duplicate_is_atomic(environment, payload):
    settings, client, merchants, _ = environment

    def send(_):
        return client.post("/v1/transactions", json=payload, headers=headers(environment))

    with ThreadPoolExecutor(max_workers=8) as executor:
        responses = list(executor.map(send, range(8)))
    assert sorted(response.status_code for response in responses) == [200] * 7 + [201]
    assert len({response.json()["transaction_id"] for response in responses}) == 1
    with connect(settings) as connection:
        for table in ["transactions", "audit_records", "outbox_events"]:
            count = connection.execute(
                f"SELECT count(*) AS n FROM {table} WHERE merchant_id=%s", (merchants[0],)
            ).fetchone()["n"]
            assert count == 1


def test_concurrent_duplicates_never_conflict_on_external_id(environment, payload):
    # Regression: a concurrent identical retry could hit the external_id constraint
    # and return 409 instead of replaying. Repeat to make the race likely to occur.
    _, client, _, _ = environment
    for trial in range(10):
        payload = dict(payload, external_id=f"race-{trial}-{uuid4().hex}")
        key = headers(environment, key=payload["external_id"])

        def send(_, body=payload, request_headers=key):
            return client.post("/v1/transactions", json=body, headers=request_headers)

        with ThreadPoolExecutor(max_workers=8) as executor:
            responses = list(executor.map(send, range(8)))
        assert sorted(response.status_code for response in responses) == [200] * 7 + [201]
        assert len({response.json()["transaction_id"] for response in responses}) == 1
    settings, _, merchants, _ = environment
    with connect(settings) as connection:
        for table in ["transactions", "audit_records", "outbox_events"]:
            count = connection.execute(
                f"SELECT count(*) AS n FROM {table} WHERE merchant_id=%s", (merchants[0],)
            ).fetchone()["n"]
            assert count == 10


class _NoRow:
    def fetchone(self):
        return None


@pytest.mark.parametrize(
    "change,status,detail",
    [
        ({}, 200, None),
        ({"amount_minor": 2501}, 409, "Idempotency key already used for a different payload"),
        ({"key": "different-key"}, 409, "External transaction ID already exists for this merchant"),
    ],
)
def test_unique_violation_recovers_only_after_rollback(environment, payload, monkeypatch, change, status, detail):
    # Deterministically simulate losing the race: the committed row is not yet visible to
    # the first lookup, and the insert then trips the external_id unique constraint.
    from app import main

    settings, client, merchants, _ = environment
    first = client.post("/v1/transactions", json=payload, headers=headers(environment))
    assert first.status_code == 201
    real_connect = main.connect
    steps = []

    class RacingConnection:
        def __enter__(self):
            self.connection = real_connect(settings)
            self.connection.__enter__()
            return self

        def __exit__(self, kind, value, traceback):
            steps.append("rolled_back" if kind else "committed")
            return self.connection.__exit__(kind, value, traceback)

        def execute(self, query, *args):
            if query.startswith("SELECT request_hash"):
                return _NoRow()
            if query.startswith("INSERT INTO transactions"):
                raise psycopg.errors.UniqueViolation("simulated external_id race")
            return self.connection.execute(query, *args)

    attempts = iter([RacingConnection()])

    def racing_connect(_settings):
        connection = next(attempts, None)
        if connection is None:
            steps.append("reread")
            return real_connect(_settings)
        return connection

    monkeypatch.setattr(main, "connect", racing_connect)
    retry_payload = {key: value for key, value in {**payload, **change}.items() if key != "key"}
    retry = client.post("/v1/transactions", json=retry_payload,
                        headers=headers(environment, key=change.get("key", "request-one")))
    assert steps == ["rolled_back", "reread"]
    assert retry.status_code == status
    if status == 200:
        assert retry.json() == first.json()
        assert retry.headers["Idempotency-Replayed"] == "true"
    else:
        assert retry.json()["detail"] == detail
    with real_connect(settings) as connection:
        for table in ["transactions", "audit_records", "outbox_events"]:
            count = connection.execute(
                f"SELECT count(*) AS n FROM {table} WHERE merchant_id=%s", (merchants[0],)
            ).fetchone()["n"]
            assert count == 1


def test_auth_and_validation(environment, payload):
    _, client, _, _ = environment
    assert client.post("/v1/transactions", json=payload).status_code == 401
    payload["amount_minor"] = 1.25
    assert client.post("/v1/transactions", json=payload, headers=headers(environment)).status_code == 422
    payload["amount_minor"] = 100
    payload["occurred_at"] = "2026-01-01T12:00:00"
    assert client.post("/v1/transactions", json=payload, headers=headers(environment)).status_code == 422


def test_later_write_failure_rolls_back(environment, payload, monkeypatch):
    from app import main

    settings, client, merchants, _ = environment
    real_connect = main.connect

    class FailingConnection:
        def __enter__(self):
            self.connection = real_connect(settings)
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
        client.post("/v1/transactions", json=payload, headers=headers(environment))
    with real_connect(settings) as connection:
        for table in ["transactions", "audit_records", "outbox_events"]:
            assert (
                connection.execute(
                    f"SELECT count(*) AS n FROM {table} WHERE merchant_id=%s", (merchants[0],)
                ).fetchone()["n"]
                == 0
            )

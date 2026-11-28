import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.settings import Settings


@pytest.fixture
def client():
    settings = Settings(
        database_url="postgresql://unused/unused",
        merchant_api_keys={"validation-merchant": "validation-only-key-at-least-24"},
        _env_file=None,
    )
    # These requests fail before persistence; lifespan/database tests live in test_api.py.
    return TestClient(create_app(settings))


def test_liveness_without_database(client):
    assert client.get("/health/live").json() == {"status": "ok"}


def test_missing_credentials(client):
    assert client.get("/v1/transactions").status_code == 401


@pytest.mark.parametrize(
    "field,value",
    [
        ("amount_minor", 1.2),
        ("amount_minor", True),
        ("amount_minor", -1),
        ("occurred_at", "2026-01-01T12:00:00"),
        ("currency", "usd"),
        ("external_id", ""),
        ("merchant_id", "another-tenant"),
    ],
)
def test_invalid_payload_rejected_before_database(client, field, value):
    payload = {
        "external_id": "test-one",
        "account_id": "test-account",
        "amount_minor": 100,
        "currency": "USD",
        "merchant_category": "retail",
        "occurred_at": "2026-01-01T12:00:00Z",
    }
    payload[field] = value
    result = client.post(
        "/v1/transactions",
        json=payload,
        headers={"X-API-Key": "validation-only-key-at-least-24", "Idempotency-Key": "test-key"},
    )
    assert result.status_code == 422

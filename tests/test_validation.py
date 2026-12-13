import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.main import create_app
from app.settings import Settings


@pytest.fixture
def client():
    settings = Settings(
        database_url="postgresql://unused/unused",
        merchant_api_keys={"validation-merchant": "validation-only-key-at-least-24"},
        _env_file=None,
        # No database here. The per-merchant rate limit counts in PostgreSQL before payload validation (so
        # malformed requests count too); it is off for this database-free client and covered in test_limits.py.
        rate_limit_requests=0,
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


def test_pool_settings_defaults_and_environment(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused/unused")
    monkeypatch.setenv("MERCHANT_API_KEYS", '{"validation-merchant": "validation-only-key-at-least-24"}')
    defaults = Settings(_env_file=None)
    assert (defaults.db_pool_max_size, defaults.db_pool_timeout_seconds) == (5, 2.0)
    monkeypatch.setenv("DB_POOL_MAX_SIZE", "12")
    monkeypatch.setenv("DB_POOL_TIMEOUT_SECONDS", "0.5")
    configured = Settings(_env_file=None)
    assert (configured.db_pool_max_size, configured.db_pool_timeout_seconds) == (12, 0.5)


@pytest.mark.parametrize(
    "name,value",
    [
        ("DB_POOL_MAX_SIZE", "0"),
        ("DB_POOL_MAX_SIZE", "101"),
        ("DB_POOL_MAX_SIZE", "five"),
        ("DB_POOL_TIMEOUT_SECONDS", "0"),
        ("DB_POOL_TIMEOUT_SECONDS", "-1"),
        ("DB_POOL_TIMEOUT_SECONDS", "61"),
        ("DB_POOL_TIMEOUT_SECONDS", "soon"),
    ],
)
def test_invalid_pool_settings_stop_startup_with_the_setting_named(monkeypatch, name, value):
    # The API builds Settings when it starts (create_app), so an invalid value stops startup.
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused/unused")
    monkeypatch.setenv("MERCHANT_API_KEYS", '{"validation-merchant": "validation-only-key-at-least-24"}')
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None)
    assert name.lower() in str(error.value)

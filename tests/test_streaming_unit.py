"""Streaming logic that needs no Kafka, Redis or database."""

import json
from uuid import uuid4

import pytest

from streaming.kafka import EventError, parse_event, partition_key


def event(version=2, **changes):
    base = {
        "event_id": str(uuid4()),
        "schema_version": version,
        "event_type": "transaction.decided",
        "merchant_id": "m",
        "account_id": "a",
        "transaction": {"external_id": "x", "account_id": "a", "amount_minor": 100, "currency": "USD",
                        "merchant_category": "retail", "occurred_at": "2026-01-01T00:00:00Z"},
        "decision": {"transaction_id": str(uuid4()), "decision": "review", "reason_codes": ["R"],
                     "rules_version": "v", "rules_digest": "d", "created_at": "2026-01-01T00:00:00Z"},
    }
    if version == 2:
        base["model_features"] = None
    base.update(changes)
    return json.dumps(base).encode()


@pytest.mark.parametrize("version", [1, 2])
def test_supported_schema_versions(version):
    assert parse_event(event(version))["schema_version"] == version


@pytest.mark.parametrize(
    "value",
    [
        b"not json",
        b"[1, 2]",
        event(3),
        event(event_type="other"),
        event(event_id="not-a-uuid"),
        event(account_id="b"),  # does not match transaction.account_id
        event(merchant_id=""),
        event(decision={"transaction_id": str(uuid4()), "decision": "maybe", "reason_codes": []}),
    ],
)
def test_invalid_events_are_permanent_errors(value):
    with pytest.raises(EventError):
        parse_event(value)


def test_partition_key_scopes_merchant_and_account():
    assert partition_key("m", "a") == partition_key("m", "a")
    assert partition_key("m", "a") != partition_key("n", "a")
    assert partition_key("m:x", "a") != partition_key("m", "x:a")  # no delimiter ambiguity

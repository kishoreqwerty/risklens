"""Kafka helpers: topic setup, partition keys, client configuration, event validation."""

import json
import time
from uuid import UUID

from confluent_kafka import KafkaException
from confluent_kafka.admin import AdminClient, ConfigResource, NewTopic

SUPPORTED_SCHEMA_VERSIONS = (1, 2)  # transaction.decided
# Outbox event types and the schema versions the publisher accepts for each.
EVENT_SCHEMAS = {"transaction.decided": (1, 2), "case.disposition_changed": (1,)}
DECISIONS = ("allow", "review", "block")


class EventError(ValueError):
    """A message that can never be processed (it is dead-lettered, not retried)."""


def partition_key(merchant_id: str, account_id: str) -> bytes:
    # Same merchant + account -> same key -> same partition (per-key produce order only).
    return json.dumps([merchant_id, account_id], separators=(",", ":")).encode()


def producer_config(settings) -> dict:
    return {
        "bootstrap.servers": settings.kafka_bootstrap_servers,
        "enable.idempotence": True,  # no broker-side duplicates from producer retries
        "acks": "all",
        "linger.ms": 5,
        "message.timeout.ms": settings.kafka_delivery_timeout_ms,
    }


def consumer_config(settings, group_id: str) -> dict:
    return {
        "bootstrap.servers": settings.kafka_bootstrap_servers,
        "group.id": group_id,
        "enable.auto.commit": False,  # offsets are committed only after processing succeeds
        "enable.auto.offset.store": False,
        "auto.offset.reset": "earliest",
        "isolation.level": "read_committed",
    }


def ensure_topic(settings, timeout: float = 30, topic: str | None = None) -> None:
    """Create the topic if needed and verify the properties correctness depends on."""
    admin = AdminClient({"bootstrap.servers": settings.kafka_bootstrap_servers})
    topic = topic or settings.kafka_topic
    futures = admin.create_topics([NewTopic(topic, num_partitions=settings.kafka_topic_partitions,
                                            replication_factor=1,
                                            config={"message.timestamp.type": "LogAppendTime"})])
    try:
        futures[topic].result(timeout)
    except KafkaException as error:
        if error.args[0].name() != "TOPIC_ALREADY_EXISTS":
            raise
    # Metadata for a just-created topic can lag briefly; wait for it before validating.
    deadline = time.monotonic() + timeout
    while True:
        metadata = admin.list_topics(topic, timeout=timeout).topics[topic]
        if metadata.error is None and len(metadata.partitions) == settings.kafka_topic_partitions:
            break
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Topic {topic} must have {settings.kafka_topic_partitions} partitions")
        time.sleep(0.2)
    resource = ConfigResource(ConfigResource.Type.TOPIC, topic)
    config = admin.describe_configs([resource])[resource].result(timeout)
    if config["message.timestamp.type"].value != "LogAppendTime":
        # The applied watermark relies on broker-assigned, per-partition monotonic timestamps.
        raise RuntimeError(f"Topic {topic} must use message.timestamp.type=LogAppendTime")


def parse_event(value: bytes | None) -> dict:
    """Validate a transaction.decided event (schema versions 1 and 2)."""
    try:
        event = json.loads(value)
    except (TypeError, ValueError) as error:
        raise EventError("Message is not JSON") from error
    if not isinstance(event, dict):
        raise EventError("Event is not an object")
    if event.get("schema_version") not in SUPPORTED_SCHEMA_VERSIONS:
        raise EventError(f"Unsupported schema_version {event.get('schema_version')!r}")
    if event.get("event_type") != "transaction.decided":
        raise EventError("Unsupported event_type")
    transaction, decision = event.get("transaction"), event.get("decision")
    if not isinstance(transaction, dict) or not isinstance(decision, dict):
        raise EventError("Missing transaction or decision")
    try:
        UUID(str(event["event_id"]))
        UUID(str(decision["transaction_id"]))
    except (KeyError, ValueError) as error:
        raise EventError("Missing or invalid event_id/transaction_id") from error
    for name in ("merchant_id", "account_id"):
        if not isinstance(event.get(name), str) or not event[name]:
            raise EventError(f"Missing {name}")
    if transaction.get("account_id") != event["account_id"]:
        raise EventError("Event account_id does not match transaction")
    if decision.get("decision") not in DECISIONS or not isinstance(decision.get("reason_codes"), list):
        raise EventError("Invalid decision")
    amount = transaction.get("amount_minor")
    if type(amount) is not int or amount <= 0 or not isinstance(transaction.get("merchant_category"), str):
        raise EventError("Invalid transaction amount or category")
    if not isinstance(transaction.get("occurred_at"), str):
        raise EventError("Missing occurred_at")
    return event

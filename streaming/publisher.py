"""Outbox publisher: committed PostgreSQL outbox events -> Kafka.

Delivery is at least once:
- A batch of unpublished rows is locked with FOR UPDATE SKIP LOCKED, so concurrent
  publishers take disjoint batches. Rows are produced with an idempotent producer
  (acks=all) and marked published (published_at = clock_timestamp(), partition, offset)
  only after Kafka's delivery report. Then the transaction commits and releases the locks.
- If a publisher dies after Kafka acknowledged but before the mark commits, the rows are
  still unpublished and will be published again: Kafka can hold duplicates. Consumers
  deduplicate by event_id and by transaction.
- Failed deliveries stay unpublished, with publish_attempts and last_publish_error updated,
  and are retried with backoff.

Ordering: the key is (merchant_id, account_id), so one account's events go to one
partition in the order they were produced. That is publish order, not event time, and not
necessarily commit order across concurrent publishers. Consumers must not assume
event-time ordering.

Run: python -m streaming.publisher
"""

import json
import logging
import signal
import threading
from dataclasses import dataclass, field

from confluent_kafka import Producer

from app.database import connect
from observability import metrics as obs
from streaming.kafka import EVENT_SCHEMAS, ensure_topic, partition_key, producer_config
from streaming.settings import StreamingSettings

log = logging.getLogger("risklens.publisher")


@dataclass
class BatchResult:
    selected: int = 0
    published: int = 0
    failed: int = 0
    acked_event_ids: list = field(default_factory=list)


def topic_for(settings, event_type: str) -> str:
    """Decision events go to the decision topic; analyst feedback to its own topic."""
    return settings.kafka_feedback_topic if event_type == "case.disposition_changed" else settings.kafka_topic


def publish_batch(settings, producer: Producer, *, after_ack=None) -> BatchResult:
    """Publish one batch. `after_ack(result)` is a test hook that runs after Kafka
    acknowledged the batch and before rows are marked published."""
    result = BatchResult()
    with connect(settings) as connection:
        rows = connection.execute(
            "SELECT id, merchant_id, event_type, schema_version, payload FROM outbox_events "
            "WHERE published_at IS NULL ORDER BY created_at, id LIMIT %s FOR UPDATE SKIP LOCKED",
            (settings.publisher_batch_size,),
        ).fetchall()
        result.selected = len(rows)
        if not rows:
            return result
        reports = {}

        def delivered(error, message, event_id):
            reports[event_id] = (error, message.partition() if error is None else None,
                                 message.offset() if error is None else None)

        invalid = {}
        for row in rows:
            event_id, payload = str(row["id"]), row["payload"]
            if row["schema_version"] not in EVENT_SCHEMAS.get(row["event_type"], ()) or not payload.get("account_id"):
                invalid[event_id] = "Unsupported event type, schema_version or missing account_id"
                continue
            producer.produce(
                topic_for(settings, row["event_type"]),
                key=partition_key(row["merchant_id"], payload["account_id"]),
                value=json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(),
                headers={"event_id": event_id, "schema_version": str(row["schema_version"]),
                         "event_type": payload.get("event_type", "")},
                on_delivery=lambda error, message, event_id=event_id: delivered(error, message, event_id),
            )
        producer.flush(settings.kafka_delivery_timeout_ms / 1000 + 5)
        result.acked_event_ids = [e for e, (error, _, _) in reports.items() if error is None]
        if after_ack is not None:
            after_ack(result)  # raising here leaves every row unpublished (rolled back)
        for row in rows:
            event_id = str(row["id"])
            error, partition, offset = reports.get(event_id, ("no delivery report", None, None))
            if event_id in invalid:
                error = invalid[event_id]
            if error is None:
                connection.execute(
                    "UPDATE outbox_events SET published_at = clock_timestamp(), kafka_partition = %s, "
                    "kafka_offset = %s, publish_attempts = publish_attempts + 1, last_publish_error = NULL "
                    "WHERE id = %s",
                    (partition, offset, row["id"]),
                )
                result.published += 1
                obs.OUTBOX_PUBLISHED.labels(obs.bounded(row["event_type"], obs.EVENT_TYPES)).inc()
            else:
                connection.execute(
                    "UPDATE outbox_events SET publish_attempts = publish_attempts + 1, last_publish_error = %s "
                    "WHERE id = %s",
                    (str(error)[:500], row["id"]),
                )
                result.failed += 1
                obs.OUTBOX_FAILED.labels(obs.bounded(row["event_type"], obs.EVENT_TYPES)).inc()
    return result


def run(settings, stop: threading.Event, *, idle_exit: bool = False, after_ack=None) -> dict:
    """Publish until stopped (or, with idle_exit, until no pending rows remain)."""
    ensure_topic(settings)
    ensure_topic(settings, topic=settings.kafka_feedback_topic)
    producer = Producer(producer_config(settings))
    totals = {"published": 0, "failed": 0, "batches": 0}
    backoff = settings.publisher_idle_seconds
    while not stop.is_set():
        try:
            batch = publish_batch(settings, producer, after_ack=after_ack)
        except Exception:
            if after_ack is not None:
                raise
            obs.OUTBOX_BATCH_ERRORS.inc()
            log.exception("Publish batch failed; retrying in %.1fs", backoff)
            stop.wait(backoff)
            backoff = min(backoff * 2, settings.publisher_max_backoff_seconds)
            continue
        totals["published"] += batch.published
        totals["failed"] += batch.failed
        totals["batches"] += 1 if batch.selected else 0
        if batch.failed:
            stop.wait(backoff)
            backoff = min(backoff * 2, settings.publisher_max_backoff_seconds)
        elif batch.selected == 0:
            if idle_exit:
                break
            backoff = settings.publisher_idle_seconds
            stop.wait(settings.publisher_idle_seconds)
        else:
            backoff = settings.publisher_idle_seconds
    producer.flush(10)
    return totals


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    settings = StreamingSettings()
    obs.start_server_from_env()
    log.info("Publishing outbox events to %s", settings.kafka_topic)
    while not stop.is_set():
        try:
            totals = run(settings, stop)
            log.info("Publisher stopped: %s", totals)
        except Exception:
            log.exception("Publisher setup failed; retrying in 5s")
            stop.wait(5)


if __name__ == "__main__":
    main()

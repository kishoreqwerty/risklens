"""Redis feature worker: applies transaction events to the Redis feature store.

Per message:
1. If the store has no `initialized` marker (first start or Redis restarted and lost data),
   rebuild it from PostgreSQL first (see rebuild()).
2. If the event carries the PostgreSQL features used for its decision (v2 model_features),
   compute the same features from Redis *before* applying the event and record the
   difference (consume-time parity), together with the API's request-time shadow result.
3. Apply the event atomically (dedup by transaction_id, late-event policy, retention trim).
Then the offset is committed.

Applied watermark (per partition, in Redis):
- After applying a message, W[p] = that message's broker append time (LogAppendTime).
  All messages appended strictly before it are applied, because a partition is consumed in
  order.
- When the consumer has reached the partition's high watermark, W[p] = the observation
  time taken just before the broker was asked for the high watermark. This check runs on
  idle polls and at least once per second under traffic, so idle partitions keep
  reporting while others are busy.
The API uses min over partitions as feature_as_of for Redis features. Watermarks are written
only while the store is initialized.

Rebuild: reads every committed transaction from PostgreSQL in one snapshot and applies it
through the same idempotent script (additive; safe alongside live consumption). Events
committed after the snapshot arrive through Kafka because their offsets are not yet
committed by this group, or they are deduplicated if they were also in the snapshot.

Run: python -m streaming.features [--rebuild]
"""

import argparse
import concurrent.futures
import json
import logging
import math
import signal
import threading
import time
from datetime import UTC, datetime

import psycopg
import redis
from confluent_kafka import TIMESTAMP_LOG_APPEND_TIME, IsolationLevel, KafkaException, TopicPartition
from confluent_kafka.admin import AdminClient, OffsetSpec
from psycopg.rows import dict_row

from app.feature_store import RedisFeatureStore
from app.features import NUMERIC_FEATURES, compute_features
from observability import metrics as obs
from streaming.consumer import Database, run_consumer
from streaming.kafka import EventError, ensure_topic, parse_event
from streaming.settings import StreamingSettings

log = logging.getLogger("risklens.features")
CONSUMER = "feature_worker"


def make_store(settings, client=None) -> RedisFeatureStore:
    client = client or redis.Redis.from_url(settings.redis_url, socket_timeout=5, socket_connect_timeout=5)
    return RedisFeatureStore(client, settings.feature_store_prefix, settings.feature_late_margin_seconds)


def rebuild(store: RedisFeatureStore, database: Database, batch: int = 500) -> dict:
    """Load every committed transaction into Redis, then write the initialized marker."""
    started = datetime.now(UTC)
    connection = database.get()
    counts = {"rows": 0, "applied": 0, "late_applied": 0, "duplicate": 0, "late_dropped": 0}
    with connection.transaction():
        snapshot = connection.execute("SELECT statement_timestamp() AS at").fetchone()["at"]
        with connection.cursor(name="feature_rebuild", row_factory=dict_row) as cursor:
            cursor.itersize = batch
            cursor.execute(
                "SELECT merchant_id, account_id, id, occurred_at, request->'amount_minor' AS amount_minor, "
                "request->>'merchant_category' AS merchant_category FROM transactions "
                "ORDER BY merchant_id, account_id, occurred_at, id"
            )
            pipeline = store.client.pipeline(transaction=False)
            pending = 0
            for row in cursor:
                store.apply(row["merchant_id"], row["account_id"], row["id"], row["occurred_at"],
                            row["amount_minor"], row["merchant_category"], client=pipeline)
                pending += 1
                counts["rows"] += 1
                if pending >= batch:
                    for outcome in pipeline.execute():
                        counts[outcome.decode() if isinstance(outcome, bytes) else outcome] += 1
                    pending = 0
            for outcome in pipeline.execute():
                counts[outcome.decode() if isinstance(outcome, bytes) else outcome] += 1
    details = {"rebuilt_at": datetime.now(UTC).isoformat(), "snapshot_at": snapshot.isoformat(),
               "started_at": started.isoformat(), **counts}
    store.set_marker(details)
    log.info("Feature store rebuilt from PostgreSQL: %s", details)
    return details


def max_abs_diff(observed: dict, expected: dict) -> float:
    return max(abs(float(observed[name]) - float(expected[name])) for name in NUMERIC_FEATURES)


class FeatureWorker:
    def __init__(self, settings, store: RedisFeatureStore, database: Database, max_rows: int = 2000):
        self.settings = settings
        self.store = store
        self.database = database
        self.max_rows = max_rows
        self.last_applied_ms: dict[int, int] = {}
        self.rebuilds = 0
        self.tick_failures = 0
        self._admin = None  # created on first tick

    def ensure_initialized(self):
        if self.store.marker() is None:
            rebuild(self.store, self.database)
            self.rebuilds += 1

    def handle(self, message):
        self.ensure_initialized()
        try:
            event = parse_event(message.value())
        except EventError:
            self._mark_invalid_if_possible(message.value())
            raise
        transaction = event["transaction"]
        merchant, account = event["merchant_id"], event["account_id"]
        transaction_id = event["decision"]["transaction_id"]
        occurred_at = datetime.fromisoformat(transaction["occurred_at"])
        if occurred_at.tzinfo is None:
            raise EventError("occurred_at must be timezone-aware")
        expected = event.get("model_features")
        consume_status, consume_diff = "not_compared", None
        if expected:
            stored = self.store.history(merchant, account, occurred_at, self.max_rows)
            window_start = math.floor(occurred_at.timestamp()) - 30 * 86400
            if stored.invalid or stored.overflow or (
                    stored.trimmed_before is not None and window_start < stored.trimmed_before):
                consume_status = "unusable"
            else:
                observed = compute_features(transaction["amount_minor"], transaction["merchant_category"],
                                            occurred_at, stored.history)
                consume_status, consume_diff = "compared", max_abs_diff(observed, expected)
        self.store.apply(merchant, account, transaction_id, occurred_at, transaction["amount_minor"],
                         transaction["merchant_category"])
        if expected:
            shadow = event.get("shadow_features") or {}
            request_status = shadow.get("status")
            request_diff = (max_abs_diff(shadow["values"], expected)
                            if request_status == "fresh" and shadow.get("values") else None)
            self.database.get().execute(
                "INSERT INTO feature_comparisons (transaction_id, merchant_id, event_id, request_time_status, "
                "request_time_max_abs_diff, consume_time_status, consume_time_max_abs_diff) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (transaction_id) DO NOTHING",
                (transaction_id, merchant, event["event_id"], request_status, request_diff, consume_status,
                 consume_diff),
            )
        kind, timestamp = message.timestamp()
        if kind == TIMESTAMP_LOG_APPEND_TIME:
            self.last_applied_ms[message.partition()] = timestamp
            self.store.set_watermark(message.partition(), timestamp)
        else:
            raise RuntimeError("Topic must use LogAppendTime for applied watermarks")

    def _mark_invalid_if_possible(self, value):
        try:
            event = json.loads(value)
            if isinstance(event.get("merchant_id"), str) and isinstance(event.get("account_id"), str):
                self.store.mark_invalid(event["merchant_id"], event["account_id"])
        except (TypeError, ValueError, AttributeError, redis.RedisError):
            pass

    def on_tick(self, consumer):
        """Advance watermarks for assigned partitions this worker has fully consumed.

        Runs on idle polls and periodically under traffic (see run_consumer), so a quiet
        partition keeps reporting while other partitions are busy.

        Housekeeping must never stop consumption: if Kafka (offset lookups), Redis or PostgreSQL
        (a rebuild) does not answer, the tick is skipped and the watermark stays where it was. Requests then see an
        older watermark, which can only make them fall back (stale_features), never use
        incomplete history. Each skip is logged and counted
        (risklens_feature_watermark_tick_failures_total)."""
        try:
            self._advance_watermarks(consumer)
        except (KafkaException, concurrent.futures.TimeoutError) as error:
            # Recreate the admin client next tick: after a broker outage its cached metadata can carry a
            # stale leader epoch, and every lookup then failed with FENCED_LEADER_EPOCH indefinitely
            # (Phase 7 reliability check).
            self._admin = None
            self._tick_failed("kafka", error)
        except redis.RedisError as error:
            self._tick_failed("redis", error)
        except psycopg.OperationalError as error:  # rebuilding an uninitialized store reads PostgreSQL
            self._tick_failed("postgres", error)

    def _tick_failed(self, dependency: str, error: Exception):
        self.tick_failures += 1
        obs.WATERMARK_TICK_FAILURES.labels(dependency).inc()
        log.warning("Watermark tick skipped (%s did not answer: %s); watermark unchanged", dependency, error)

    def _advance_watermarks(self, consumer):
        """Fully consumed partitions (position >= high watermark) report a watermark taken before the
        high watermarks were read, so it can only be conservative.

        The high watermarks come from one batched ListOffsets request on a separate admin connection.
        Phase 7: these used to be per-partition consumer.get_watermark_offsets(cached=False) calls, which
        share the consumer's broker connection and queue behind its fetch long-polls (librdkafka logs
        "held back by preceding FetchRequest"). After a 10 s Kafka pause in the reliability check, six
        such calls per tick, every second under traffic, cut the worker to about one message per 4 s and
        it did not catch up. The cached high watermark is not used: it can predate observed_ms."""
        if self.store.marker() is None:
            self.ensure_initialized()
            return
        assignment = consumer.assignment()
        if not assignment:
            return
        observed_ms = int(time.time() * 1000)
        if self._admin is None:
            self._admin = AdminClient({"bootstrap.servers": self.settings.kafka_bootstrap_servers})
        futures = self._admin.list_offsets(
            {TopicPartition(tp.topic, tp.partition): OffsetSpec.latest() for tp in assignment},
            isolation_level=IsolationLevel.READ_UNCOMMITTED, request_timeout=5)  # latest = high watermark
        highs = {(tp.topic, tp.partition): future.result(timeout=10).offset for tp, future in futures.items()}
        offsets, unknown = {}, []
        for position in consumer.position(list(assignment)):  # local state, no request
            key = (position.topic, position.partition)
            if position.offset >= 0:
                offsets[key] = position.offset
                continue
            # Nothing read yet in this assignment: the group's committed offset, else the low watermark.
            committed = consumer.committed([TopicPartition(*key)], timeout=5)
            if committed and committed[0].offset >= 0:
                offsets[key] = committed[0].offset
            else:
                unknown.append(TopicPartition(*key))
        if unknown:
            lows = self._admin.list_offsets({tp: OffsetSpec.earliest() for tp in unknown}, request_timeout=5)
            offsets.update({(tp.topic, tp.partition): f.result(timeout=10).offset for tp, f in lows.items()})
        for (topic, partition), offset in offsets.items():
            if offset >= highs[(topic, partition)]:
                self.store.set_watermark(partition, observed_ms)


def run(settings, stop, store=None, **options) -> dict:
    ensure_topic(settings)
    database = Database(settings)
    worker = FeatureWorker(settings, store or make_store(settings), database)
    try:
        worker.ensure_initialized()
        totals = run_consumer(CONSUMER, settings, settings.feature_consumer_group, worker.handle, stop, database,
                              on_tick=worker.on_tick, **options)
        totals["rebuilds"] = worker.rebuilds
        totals["watermark_tick_failures"] = worker.tick_failures
        return totals
    finally:
        database.close()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser()
    parser.add_argument("--rebuild", action="store_true", help="rebuild from PostgreSQL, then exit")
    args = parser.parse_args()
    settings = StreamingSettings()
    if args.rebuild:
        database = Database(settings)
        print(json.dumps(rebuild(make_store(settings), database)))
        database.close()
        return
    obs.start_server_from_env()  # only when METRICS_PORT is set
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    while not stop.is_set():
        try:
            log.info("Feature worker stopped: %s", run(settings, stop))
        except Exception:
            log.exception("Feature worker failed; restarting in 5s")
            stop.wait(5)


if __name__ == "__main__":
    main()

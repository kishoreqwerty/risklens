"""Report Phase 3 pipeline state from PostgreSQL, Kafka and Redis (development check).

    docker compose --profile ml run --rm --no-deps trainer python -m scripts.streaming_report [--run-id ID]

Counts come from authoritative sources: outbox and case tables in PostgreSQL, messages
actually read back from the Kafka topic, committed consumer offsets versus partition high
watermarks, and the Redis applied watermark. With --run-id, transaction-level figures are
limited to transactions whose external_id starts with that replay run ID.
"""

import argparse
import json
import time
from collections import Counter
from uuid import uuid4

import redis
from confluent_kafka import Consumer, TopicPartition

from app.feature_store import RedisFeatureStore
from streaming.consumer import Database
from streaming.settings import StreamingSettings


def topic_messages(settings):
    consumer = Consumer({"bootstrap.servers": settings.kafka_bootstrap_servers, "group.id": f"report-{uuid4().hex}",
                         "enable.auto.commit": False})
    highs, partitions = {}, []
    for partition in range(settings.kafka_topic_partitions):
        tp = TopicPartition(settings.kafka_topic, partition)
        low, high = consumer.get_watermark_offsets(tp, timeout=10)
        highs[partition] = high
        if high > low:
            partitions.append(TopicPartition(settings.kafka_topic, partition, low))
    consumer.assign(partitions)
    remaining = {tp.partition for tp in partitions}
    counts = Counter()
    deadline = time.monotonic() + 120
    while remaining and time.monotonic() < deadline:
        message = consumer.poll(1.0)
        if message is None or message.error():
            continue
        counts[dict(message.headers() or []).get("event_id", b"").decode()] += 1
        if message.offset() + 1 >= highs[message.partition()]:
            remaining.discard(message.partition())
    consumer.close()
    return highs, counts


def group_lag(settings, group, highs):
    consumer = Consumer({"bootstrap.servers": settings.kafka_bootstrap_servers, "group.id": group,
                         "enable.auto.commit": False})
    committed = consumer.committed([TopicPartition(settings.kafka_topic, p) for p in highs], timeout=10)
    consumer.close()
    lag = {}
    for tp in committed:
        position = max(tp.offset, 0)
        lag[tp.partition] = highs[tp.partition] - position
    return {"total": sum(lag.values()), "by_partition": lag}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-id", help="limit transaction-level figures to this replay run")
    args = parser.parse_args()
    settings = StreamingSettings()
    database = Database(settings)
    db = database.get()
    scope = "t.external_id LIKE %s" if args.run_id else "TRUE"
    params = (args.run_id + ".%",) if args.run_id else ()

    def one(sql, extra=()):
        return db.execute(sql, params + extra).fetchone()

    outbox = one(
        "SELECT count(*) AS events, count(*) FILTER (WHERE o.published_at IS NOT NULL) AS published, "
        "count(*) FILTER (WHERE o.published_at IS NULL) AS pending, "
        "count(*) FILTER (WHERE o.schema_version = 1) AS v1, count(*) FILTER (WHERE o.schema_version = 2) AS v2, "
        "count(*) FILTER (WHERE o.publish_attempts > 1) AS republished_rows, "
        "count(*) FILTER (WHERE o.last_publish_error IS NOT NULL) AS with_error "
        f"FROM outbox_events o JOIN transactions t ON t.id = o.transaction_id WHERE {scope}")
    cases = one(
        "SELECT count(*) FILTER (WHERE t.decision->>'decision' IN ('review','block')) AS expected, "
        "count(c.id) AS actual, "
        "count(*) FILTER (WHERE t.decision->>'decision' IN ('review','block') AND c.id IS NULL) AS missing, "
        "count(c.id) FILTER (WHERE t.decision->>'decision' NOT IN ('review','block')) AS unexpected, "
        "count(c.id) FILTER (WHERE c.merchant_id <> t.merchant_id) AS merchant_mismatch, "
        "count(c.id) FILTER (WHERE c.decision <> t.decision->>'decision') AS decision_mismatch "
        f"FROM transactions t LEFT JOIN review_cases c ON c.transaction_id = t.id WHERE {scope}")
    duplicate_cases = one(
        "SELECT count(*) AS n FROM (SELECT c.transaction_id FROM review_cases c JOIN transactions t "
        f"ON t.id = c.transaction_id WHERE {scope} GROUP BY c.transaction_id HAVING count(*) > 1) d")["n"]
    ledger = db.execute(
        "SELECT p.consumer, p.outcome, count(*) AS n FROM consumer_processed_events p "
        f"JOIN transactions t ON t.id = p.transaction_id WHERE {scope} GROUP BY 1, 2 ORDER BY 1, 2",
        params).fetchall()
    comparisons = db.execute(
        "SELECT f.request_time_status, f.consume_time_status, count(*) AS n, "
        "count(*) FILTER (WHERE f.request_time_max_abs_diff > 1e-9) AS request_mismatch, "
        "count(*) FILTER (WHERE f.consume_time_max_abs_diff > 1e-9) AS consume_mismatch, "
        "max(f.request_time_max_abs_diff) AS request_max, max(f.consume_time_max_abs_diff) AS consume_max "
        f"FROM feature_comparisons f JOIN transactions t ON t.id = f.transaction_id WHERE {scope} GROUP BY 1, 2",
        params).fetchall()
    shadow_reasons = db.execute(
        "SELECT o.payload->'shadow_features'->>'status' AS status, "
        "o.payload->'shadow_features'->>'fallback_reason' AS reason, count(*) AS n FROM outbox_events o "
        f"JOIN transactions t ON t.id = o.transaction_id WHERE {scope} AND o.schema_version = 2 GROUP BY 1, 2",
        params).fetchall()
    assessments = db.execute(
        "SELECT t.decision->'model_assessment'->>'feature_source' AS source, "
        "t.decision->'model_assessment'->>'status' AS status, "
        "t.decision->'model_assessment'->>'fallback_reason' AS reason, count(*) AS n "
        f"FROM transactions t WHERE {scope} GROUP BY 1, 2, 3", params).fetchall()
    dead_letters = db.execute("SELECT consumer, count(*) AS n FROM consumer_dead_letters WHERE topic = %s "
                              "GROUP BY 1", (settings.kafka_topic,)).fetchall()
    database.close()

    highs, counts = topic_messages(settings)
    store = RedisFeatureStore(redis.Redis.from_url(settings.redis_url), settings.feature_store_prefix)
    raw = store.client.hgetall(f"{settings.feature_store_prefix}:watermark")
    now_ms = time.time() * 1000
    report = {
        "scope": {"run_id": args.run_id} if args.run_id else "all transactions",
        "outbox": dict(outbox),
        "kafka_topic": {"topic": settings.kafka_topic, "messages": sum(counts.values()),
                        "distinct_event_ids": len(counts),
                        "event_ids_published_more_than_once": sum(1 for n in counts.values() if n > 1)},
        "cases": {**dict(cases), "duplicate_cases": duplicate_cases},
        "consumer_ledger": [dict(r) for r in ledger],
        "consumer_lag": {group: group_lag(settings, group, highs)
                         for group in (settings.case_consumer_group, settings.feature_consumer_group)},
        "dead_letters": [dict(r) for r in dead_letters],
        "decision_feature_assessments": [dict(r) for r in assessments],
        "shadow_feature_status": [dict(r) for r in shadow_reasons],
        "feature_comparisons": [dict(r) for r in comparisons],
        "redis": {"initialized": store.marker(),
                  "watermark_age_seconds": {k.decode(): round((now_ms - int(v)) / 1000, 2) for k, v in raw.items()}},
    }
    print(json.dumps(report, indent=2, default=str, sort_keys=True))


if __name__ == "__main__":
    main()

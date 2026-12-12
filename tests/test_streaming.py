"""Integration tests against real PostgreSQL, Kafka and Redis.

Requires TEST_DATABASE_URL, TEST_KAFKA_BOOTSTRAP_SERVERS and TEST_REDIS_URL (use a Redis
database dedicated to tests). Every test uses its own topic, consumer groups, Redis key
prefix and merchants, and removes them afterwards.
"""

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
import redis
from confluent_kafka import Consumer, Producer, TopicPartition
from confluent_kafka.admin import AdminClient
from fastapi.testclient import TestClient

from app.database import connect, migrate
from app.feature_store import RedisFeatureStore
from app.features import NUMERIC_FEATURES, PriorTransaction, compute_features
from app.main import create_app
from app.settings import Settings
from streaming import cases, features, publisher
from streaming.consumer import Database
from streaming.kafka import ensure_topic, partition_key
from streaming.settings import StreamingSettings

pytestmark = pytest.mark.integration
PARTITIONS = 3
CLEANUP = ["feature_comparisons", "review_cases", "consumer_processed_events", "outbox_events", "audit_records",
           "transactions"]


@pytest.fixture
def stack(model_bundles):
    database_url = os.getenv("TEST_DATABASE_URL")
    kafka = os.getenv("TEST_KAFKA_BOOTSTRAP_SERVERS")
    redis_url = os.getenv("TEST_REDIS_URL")
    if not (database_url and kafka and redis_url):
        pytest.skip("Set TEST_DATABASE_URL, TEST_KAFKA_BOOTSTRAP_SERVERS and TEST_REDIS_URL")
    suffix = uuid4().hex[:12]
    merchants = [f"stream-a-{suffix}", f"stream-b-{suffix}"]
    keys = {merchant: uuid4().hex for merchant in merchants}
    streaming = StreamingSettings(
        database_url=database_url, kafka_bootstrap_servers=kafka, kafka_topic=f"test-decided-{suffix}",
        kafka_topic_partitions=PARTITIONS, redis_url=redis_url, feature_store_prefix=f"test:{suffix}",
        case_consumer_group=f"test-cases-{suffix}", feature_consumer_group=f"test-features-{suffix}",
        consumer_poll_seconds=0.2, publisher_idle_seconds=0.05, _env_file=None,
    )
    base = Settings(database_url=database_url, merchant_api_keys=keys, _env_file=None)
    migrate(base)
    ensure_topic(streaming)
    client = redis.Redis.from_url(redis_url)
    store = RedisFeatureStore(client, streaming.feature_store_prefix, streaming.feature_late_margin_seconds)
    clients = []

    def make_app(**overrides):
        options = {"model_bundle_path": model_bundles["v1"], "redis_url": redis_url,
                   "feature_store_prefix": streaming.feature_store_prefix, "kafka_topic_partitions": PARTITIONS,
                   **overrides}
        app_client = TestClient(create_app(Settings(database_url=database_url, merchant_api_keys=keys,
                                                    _env_file=None, **options)))
        app_client.__enter__()
        clients.append(app_client)
        return app_client

    def post(app_client, tenant=0, **fields):
        payload = {"external_id": uuid4().hex, "account_id": "acct-1", "amount_minor": 2500, "currency": "USD",
                   "merchant_category": "retail", "occurred_at": datetime.now(UTC).isoformat()}
        payload.update(fields)
        if isinstance(payload["occurred_at"], datetime):
            payload["occurred_at"] = payload["occurred_at"].isoformat()
        response = app_client.post("/v1/transactions", json=payload, headers={
            "X-API-Key": keys[merchants[tenant]], "Idempotency-Key": payload["external_id"]})
        assert response.status_code == 201, response.text
        return response.json()

    def query(sql, params=()):
        with connect(base) as connection:
            return connection.execute(sql, params).fetchall()

    yield SimpleNamespace(make_app=make_app, post=post, query=query, streaming=streaming, store=store,
                          merchants=merchants, base=base, redis=client)
    for app_client in clients:
        app_client.__exit__(None, None, None)
    with connect(base) as connection:
        for table in CLEANUP:
            # Table names come only from this fixed internal list.
            connection.execute(f"DELETE FROM {table} WHERE merchant_id = ANY(%s)", (merchants,))
        connection.execute("DELETE FROM consumer_dead_letters WHERE topic = %s", (streaming.kafka_topic,))
    for key in client.scan_iter(match=f"{streaming.feature_store_prefix}:*"):
        client.delete(key)
    AdminClient({"bootstrap.servers": kafka}).delete_topics([streaming.kafka_topic])


def our_pending(stack):
    return stack.query("SELECT count(*) AS n FROM outbox_events WHERE published_at IS NULL AND merchant_id = ANY(%s)",
                       (stack.merchants,))[0]["n"]


def publish(stack, **options):
    return publisher.run(stack.streaming, threading.Event(), idle_exit=True, **options)


def topic_size(stack) -> int:
    consumer = Consumer({"bootstrap.servers": stack.streaming.kafka_bootstrap_servers, "group.id": "size-probe"})
    total = 0
    for partition in range(PARTITIONS):
        low, high = consumer.get_watermark_offsets(TopicPartition(stack.streaming.kafka_topic, partition), timeout=10)
        total += high - low
    consumer.close()
    return total


def read_topic(stack, expected: int, timeout: float = 30):
    consumer = Consumer({"bootstrap.servers": stack.streaming.kafka_bootstrap_servers,
                         "group.id": f"reader-{uuid4().hex}", "auto.offset.reset": "earliest",
                         "enable.auto.commit": False})
    consumer.subscribe([stack.streaming.kafka_topic])
    messages, deadline = [], time.monotonic() + timeout
    while len(messages) < expected and time.monotonic() < deadline:
        message = consumer.poll(0.5)
        if message is not None and not message.error():
            messages.append(message)
    consumer.close()
    return messages


def consume(module, stack, messages: int, timeout: float = 60, **options):
    """Run a consumer until it processed `messages` messages, bounded by a watchdog.

    Fails with a diagnostic (instead of returning short) if the watchdog stopped it first, so a
    slow broker shows up here rather than as a confusing assertion later."""
    stop = threading.Event()
    watchdog = threading.Timer(timeout, stop.set)
    watchdog.start()
    started = time.monotonic()
    try:
        totals = module.run(stack.streaming, stop, max_messages=messages, **options)
    finally:
        watchdog.cancel()
    assert totals["processed"] >= messages, (
        f"{module.__name__} processed {totals['processed']} of {messages} messages before the {timeout:.0f}s watchdog "
        f"({time.monotonic() - started:.1f}s elapsed); totals={totals}, unpublished={our_pending(stack)}")
    return totals


def watermarks_ms(stack) -> dict[int, int]:
    raw = stack.redis.hgetall(f"{stack.streaming.feature_store_prefix}:watermark")
    return {int(k): int(v) for k, v in raw.items()}


def advance_watermarks(stack, timeout: float = 60):
    """Run an idle feature worker until every partition's watermark makes our published events usable.

    Readiness condition, not a poll count: the request path treats an event as possibly in flight
    unless it was published before watermark - grace (feature_watermark_grace_seconds, default 1 s),
    so this waits until every partition reports a watermark after max(now, last publication + grace).
    An idle worker only reports partitions it has been assigned, and joining the consumer group can
    take seconds on a loaded broker. Earlier this helper stopped after 25 empty polls whether or not
    the worker had been assigned anything, which could silently leave old watermarks behind."""
    grace_ms = int(Settings.model_fields["feature_watermark_grace_seconds"].default * 1000)
    published = stack.query("SELECT max(published_at) AS at FROM outbox_events WHERE merchant_id = ANY(%s)",
                            (stack.merchants,))[0]["at"]
    since_ms = int(time.time() * 1000)
    if published is not None:
        since_ms = max(since_ms, int(published.timestamp() * 1000) + grace_ms + 1)
    stop, outcome = threading.Event(), {}

    def work():
        try:
            outcome["totals"] = features.run(stack.streaming, stop)
        except Exception as error:  # noqa: BLE001 - reported below with the diagnostics
            outcome["error"] = error

    thread = threading.Thread(target=work, daemon=True)
    started = time.monotonic()
    thread.start()
    try:
        while time.monotonic() - started < timeout and thread.is_alive():
            current = watermarks_ms(stack)
            if all(current.get(p, 0) >= since_ms for p in range(PARTITIONS)):
                break
            time.sleep(0.05)
    finally:
        stop.set()
        thread.join(30)
    current = watermarks_ms(stack)
    behind = {p: current.get(p) for p in range(PARTITIONS) if current.get(p, 0) < since_ms}
    assert not behind and "error" not in outcome and not thread.is_alive(), (
        f"watermarks not advanced within {timeout:.0f}s ({time.monotonic() - started:.1f}s elapsed): "
        f"partitions behind={behind} (ms, wanted >= {since_ms}), worker still running 30 s after stop={thread.is_alive()}, "
        f"worker error={outcome.get('error')!r}, totals={outcome.get('totals')}")
    return outcome["totals"]


def cases_for(stack):
    return stack.query("SELECT * FROM review_cases WHERE merchant_id = ANY(%s) ORDER BY created_at", (stack.merchants,))


# ---- Publisher ---------------------------------------------------------------------


def test_publishes_v1_and_v2_events_after_acknowledgement(stack):
    app = stack.make_app()
    v2 = [stack.post(app, account_id=f"acct-{i % 2}") for i in range(4)]
    # A version-1 event as written by the Phase 1 release.
    request = {"external_id": uuid4().hex, "account_id": "legacy", "amount_minor": 1000, "currency": "USD",
               "merchant_category": "retail", "occurred_at": "2026-11-01T00:00:00Z"}
    legacy_decision = {"transaction_id": str(uuid4()), "external_id": request["external_id"], "decision": "allow",
                       "action_mode": "simulated", "reason_codes": ["NO_RULE_TRIGGERED"], "rules_version": "demo-rules-v1",
                       "rules_digest": "legacy", "created_at": "2026-11-01T00:00:01Z"}
    legacy_event = {"event_id": str(uuid4()), "schema_version": 1, "event_type": "transaction.decided",
                    "merchant_id": stack.merchants[0], "account_id": "legacy", "transaction": request,
                    "decision": legacy_decision}
    with connect(stack.base) as connection:
        from psycopg.types.json import Jsonb

        connection.execute(
            "INSERT INTO transactions (id, merchant_id, external_id, idempotency_key, request_hash, request, decision, "
            "account_id, occurred_at) VALUES (%s,%s,%s,%s,'h',%s,%s,%s,%s)",
            (legacy_decision["transaction_id"], stack.merchants[0], request["external_id"], request["external_id"],
             Jsonb(request), Jsonb(legacy_decision), "legacy", request["occurred_at"]))
        connection.execute(
            "INSERT INTO outbox_events (id, merchant_id, transaction_id, event_type, schema_version, payload) "
            "VALUES (%s,%s,%s,'transaction.decided',1,%s)",
            (legacy_event["event_id"], stack.merchants[0], legacy_decision["transaction_id"], Jsonb(legacy_event)))
    assert our_pending(stack) == 5
    from prometheus_client import REGISTRY

    published_before = REGISTRY.get_sample_value("risklens_outbox_published_total",
                                                 {"event_type": "transaction.decided"}) or 0.0
    publish(stack)
    # The publisher's counter moves with acknowledged events (other tests' rows may be published too).
    assert (REGISTRY.get_sample_value("risklens_outbox_published_total", {"event_type": "transaction.decided"})
            or 0.0) >= published_before + 5
    assert our_pending(stack) == 0
    rows = {str(r["id"]): r for r in stack.query(
        "SELECT id, schema_version, payload, kafka_partition, kafka_offset, publish_attempts, published_at "
        "FROM outbox_events WHERE merchant_id = ANY(%s)", (stack.merchants,))}
    assert all(r["published_at"] and r["kafka_offset"] is not None and r["publish_attempts"] == 1 for r in rows.values())
    messages = read_topic(stack, 5)
    assert len(messages) == 5
    partitions_by_key = {}
    for message in messages:
        headers = {k: v.decode() for k, v in message.headers()}
        row = rows[headers["event_id"]]
        assert json.loads(message.value()) == row["payload"]
        assert headers["schema_version"] == str(row["schema_version"])
        assert message.key() == partition_key(row["payload"]["merchant_id"], row["payload"]["account_id"])
        assert (message.partition(), message.offset()) == (row["kafka_partition"], row["kafka_offset"])
        partitions_by_key.setdefault(message.key(), set()).add(message.partition())
    assert all(len(found) == 1 for found in partitions_by_key.values())  # one partition per merchant+account
    assert {r["schema_version"] for r in rows.values()} == {1, 2}
    assert len(v2) == 4


def test_publisher_crash_after_ack_republishes_and_consumers_deduplicate(stack):
    app = stack.make_app()
    decided = [stack.post(app, account_id=f"acct-{i}", amount_minor=100000) for i in range(3)]  # rule review

    def crash(result):
        raise RuntimeError("simulated publisher crash after Kafka acknowledgement")

    with pytest.raises(RuntimeError, match="simulated"):
        publish(stack, after_ack=crash)
    assert our_pending(stack) == 3  # acknowledged but not marked: still pending
    assert topic_size(stack) == 3
    publish(stack)
    assert our_pending(stack) == 0
    assert topic_size(stack) == 6  # duplicates in Kafka: at-least-once delivery
    totals = consume(cases, stack, 6)
    assert totals["processed"] == 6
    found = cases_for(stack)
    assert sorted(str(c["transaction_id"]) for c in found) == sorted(d["transaction_id"] for d in decided)
    outcomes = stack.query("SELECT outcome, count(*) AS n FROM consumer_processed_events WHERE merchant_id = ANY(%s) "
                           "GROUP BY outcome", (stack.merchants,))
    assert {r["outcome"]: r["n"] for r in outcomes} == {"case_created": 3}  # duplicates never reached the ledger twice


def test_concurrent_publishers_publish_each_event_once(stack):
    app = stack.make_app(model_bundle_path=None)
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda i: stack.post(app, account_id=f"acct-{i % 7}"), range(60)))
    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(lambda _: publish(stack), range(3)))
    assert sum(r["published"] for r in results) == 60
    assert our_pending(stack) == 0
    messages = read_topic(stack, 60)
    event_ids = [dict(m.headers())["event_id"] for m in messages]
    assert len(event_ids) == 60 and len(set(event_ids)) == 60
    assert topic_size(stack) == 60


# ---- Case consumer -----------------------------------------------------------------


def test_case_consumer_crash_before_offset_commit_creates_one_case(stack):
    app = stack.make_app(model_bundle_path=None)
    decided = [stack.post(app, account_id=f"acct-{i}", amount_minor=500000) for i in range(4)]  # rule block
    publish(stack)

    def crash(message):
        raise RuntimeError("simulated consumer crash after database commit")

    with pytest.raises(RuntimeError, match="simulated"):
        consume(cases, stack, 4, before_commit=crash)
    assert len(cases_for(stack)) == 1  # written, offset not committed
    consume(cases, stack, 4)  # the first message is redelivered
    found = cases_for(stack)
    assert len(found) == 4
    assert sorted(str(c["transaction_id"]) for c in found) == sorted(d["transaction_id"] for d in decided)
    assert stack.query("SELECT count(*) AS n FROM consumer_processed_events WHERE merchant_id = ANY(%s)",
                       (stack.merchants,))[0]["n"] == 4


def test_cases_keep_provenance_and_tenant_isolation(stack):
    app = stack.make_app()
    allow = stack.post(app, amount_minor=2500)
    review = stack.post(app, amount_minor=90000)  # model escalation
    block = stack.post(app, amount_minor=500000)
    other = stack.post(app, tenant=1, amount_minor=100000)  # same account_id, other merchant
    publish(stack)
    # Forged events: merchant B claiming merchant A's transaction, and a tampered decision.
    producer = Producer({"bootstrap.servers": stack.streaming.kafka_bootstrap_servers})
    stored = stack.query("SELECT payload FROM outbox_events WHERE transaction_id = %s", (review["transaction_id"],))[0]
    forged = dict(stored["payload"], event_id=str(uuid4()), merchant_id=stack.merchants[1])
    tampered = dict(stored["payload"], event_id=str(uuid4()),
                    decision=dict(stored["payload"]["decision"], decision="allow"))
    for event in (forged, tampered):
        producer.produce(stack.streaming.kafka_topic, key=b"forged", value=json.dumps(event).encode())
    producer.flush(10)
    consume(cases, stack, 6)

    found = {str(c["transaction_id"]): c for c in cases_for(stack)}
    assert set(found) == {review["transaction_id"], block["transaction_id"], other["transaction_id"]}
    assert allow["transaction_id"] not in found
    review_case, block_case = found[review["transaction_id"]], found[block["transaction_id"]]
    assert (review_case["decision"], review_case["simulated_action"]) == ("review", "none")
    assert (block_case["decision"], block_case["simulated_action"]) == ("block", "simulated_block")
    assert review_case["reason_codes"] == ["MODEL_FRAUD_SCORE_REVIEW"]
    assert review_case["model_assessment"] == review["model_assessment"]
    assert (review_case["rules_version"], review_case["rules_digest"]) == (review["rules_version"],
                                                                           review["rules_digest"])
    assert all(c["analyst_disposition"] is None and c["case_status"] == "open" for c in found.values())
    assert found[other["transaction_id"]]["merchant_id"] == stack.merchants[1]
    assert found[review["transaction_id"]]["merchant_id"] == stack.merchants[0]
    letters = stack.query("SELECT error FROM consumer_dead_letters WHERE topic = %s ORDER BY id",
                          (stack.streaming.kafka_topic,))
    assert [r["error"] for r in letters] == ["Event merchant/account does not match the stored transaction",
                                             "Event decision does not match the stored decision"]


def test_reconciliation_creates_only_missing_cases(stack):
    app = stack.make_app(model_bundle_path=None)
    for i in range(3):
        stack.post(app, account_id=f"acct-{i}", amount_minor=100000)
    stack.post(app, amount_minor=2500)
    database = Database(stack.streaming)
    assert cases.reconcile(database.get(), stack.merchants[0]) == 3
    assert cases.reconcile(database.get(), stack.merchants[0]) == 0
    database.close()
    publish(stack)
    consume(cases, stack, 4)
    found = cases_for(stack)
    assert len(found) == 3 and {c["created_by"] for c in found} == {"reconciliation"}
    outcomes = stack.query("SELECT outcome FROM consumer_processed_events WHERE merchant_id = ANY(%s)",
                           (stack.merchants,))
    assert sorted(r["outcome"] for r in outcomes) == ["case_exists"] * 3 + ["no_case"]


# ---- Redis features ----------------------------------------------------------------


def test_redis_features_match_postgres_with_late_and_same_second_events(stack):
    # A running worker initializes the store before traffic arrives.
    database = Database(stack.streaming)
    features.rebuild(stack.store, database)
    database.close()
    app = stack.make_app(feature_shadow_source="redis")
    base = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=3)
    plan = [base, base, base + timedelta(minutes=10), base + timedelta(minutes=40),
            base + timedelta(minutes=5),  # late: occurred before the previous one, submitted after it
            base + timedelta(hours=1)]
    posted = [stack.post(app, account_id="acct-x", occurred_at=moment, amount_minor=1000 * (i + 1))
              for i, moment in enumerate(plan)]
    publish(stack)
    consume(features, stack, len(posted))
    comparisons = stack.query("SELECT * FROM feature_comparisons WHERE merchant_id = ANY(%s)", (stack.merchants,))
    assert len(comparisons) == len(posted)
    assert all(c["consume_time_status"] == "compared" and c["consume_time_max_abs_diff"] == 0 for c in comparisons)
    meta = stack.store.account_meta(stack.merchants[0], "acct-x")
    assert (meta["applied"], meta["late_applied"]) == ("6", "1")

    # The second same-second event must not see the first.
    events = {str(r["transaction_id"]): r["payload"] for r in stack.query(
        "SELECT transaction_id, payload FROM outbox_events WHERE merchant_id = %s", (stack.merchants[0],))}
    assert events[posted[1]["transaction_id"]]["model_features"]["prior_count_30d"] == 0
    # The late event sees only the two earlier-occurring (same-second) events.
    assert events[posted[4]["transaction_id"]]["model_features"]["prior_count_30d"] == 2

    # A same-second sibling of the transaction scored below, already applied to Redis.
    moment = base + timedelta(hours=2)
    stack.post(app, account_id="acct-x", occurred_at=moment, amount_minor=777)
    publish(stack)
    consume(features, stack, 1)
    # With caught-up watermarks, the Redis source serves the same features as PostgreSQL.
    advance_watermarks(stack)
    redis_app = stack.make_app(feature_source="redis")
    scored = stack.post(redis_app, account_id="acct-x", occurred_at=moment, amount_minor=5000)
    assessment = scored["model_assessment"]
    assert (assessment["status"], assessment["feature_source"]) == ("scored", "redis")
    event = stack.query("SELECT payload FROM outbox_events WHERE transaction_id = %s",
                        (scored["transaction_id"],))[0]["payload"]
    rows = stack.query("SELECT occurred_at, request FROM transactions WHERE merchant_id = %s AND account_id = 'acct-x' "
                       "AND id <> %s", (stack.merchants[0], scored["transaction_id"]))
    expected = compute_features(5000, "retail", moment, [
        PriorTransaction(r["occurred_at"], r["request"]["amount_minor"], r["request"]["merchant_category"])
        for r in rows])
    assert event["model_features"] == pytest.approx(expected)
    # Neither the current transaction nor its same-second sibling is history: 6 earlier events.
    assert event["model_features"]["prior_count_30d"] == 6


def test_redis_source_fallbacks_are_explicit(stack):
    # This test is about freshness rules, not Redis latency, so it gives request-time Redis reads an
    # explicit 2 s budget. With the 100 ms default, one CI run on a loaded host got
    # FEATURE_STORE_UNAVAILABLE here: correct product behaviour (see
    # test_slow_redis_falls_back_within_the_request_budget), but not what this test checks.
    app = stack.make_app(feature_source="redis", redis_timeout_ms=2000)

    def assessment(**fields):
        body = stack.post(app, **fields)
        return body["decision"], body["model_assessment"]

    def outcome(**fields):
        result = assessment(**fields)[1]
        return result["status"], result["fallback_reason"]

    now = datetime.now(UTC)
    decision, result = assessment(amount_minor=90000, occurred_at=now - timedelta(minutes=3))
    assert decision == "allow"  # rule-only fallback: the model would have escalated
    assert (result["status"], result["fallback_reason"]) == ("stale_features", "FEATURE_STORE_NOT_INITIALIZED")
    assert result["fraud_probability"] is None and result["feature_source"] == "redis"

    stack.store.set_marker({"test": True})
    assert outcome(occurred_at=now - timedelta(minutes=2)) == ("stale_features", "FEATURE_WATERMARK_MISSING")
    for partition in range(PARTITIONS):
        stack.store.set_watermark(partition, int(time.time() * 1000))
    # acct-1 has earlier committed events that were never published or applied.
    assert outcome(occurred_at=now - timedelta(minutes=1)) == ("stale_features", "FEATURE_PIPELINE_BEHIND")
    # Same-second events are not history, so they cannot make the pipeline "behind".
    same_second = stack.post(app, account_id="solo", occurred_at=now)
    stack.post(app, account_id="solo", occurred_at=now)
    assert (same_second["model_assessment"]["status"], same_second["model_assessment"]["fallback_reason"]) == \
        ("scored", None)

    publish(stack)
    consume(features, stack, 5)  # the five transactions posted above
    advance_watermarks(stack)
    assert outcome(account_id="fresh-account") == ("scored", None)

    # Retention: a transaction older than the account's newest event minus the late margin.
    old = datetime.now(UTC) - timedelta(days=40)
    assert outcome(occurred_at=old) == ("invalid_features", "OUTSIDE_FEATURE_RETENTION")

    unreachable = stack.make_app(feature_source="redis", redis_url="redis://127.0.0.1:1/0", redis_timeout_ms=50)
    body = stack.post(unreachable, account_id="any")
    assert body["model_assessment"]["fallback_reason"] == "FEATURE_STORE_UNAVAILABLE"


def test_slow_redis_falls_back_within_the_request_budget(stack):
    """A Redis that accepts connections but does not answer (an overloaded or paused server) costs a
    request at most about the configured budget and yields an explicit rule-only fallback."""
    import socket

    silent = socket.socket()
    silent.bind(("127.0.0.1", 0))
    silent.listen(16)  # accepts (via the backlog) and never replies
    try:
        port = silent.getsockname()[1]
        app = stack.make_app(feature_source="redis", redis_url=f"redis://127.0.0.1:{port}/0", redis_timeout_ms=100)
        started = time.monotonic()
        body = stack.post(app, account_id="any", amount_minor=90000)
        elapsed = time.monotonic() - started
    finally:
        silent.close()
    assert (body["model_assessment"]["status"], body["model_assessment"]["fallback_reason"]) == \
        ("stale_features", "FEATURE_STORE_UNAVAILABLE")
    assert body["decision"] == "allow"  # rules only
    assert elapsed < 2.0, f"request took {elapsed:.2f}s with a 100 ms Redis budget"


def test_redis_restart_rebuilds_from_postgres(stack):
    app = stack.make_app()
    base = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=2)
    for i in range(5):
        stack.post(app, account_id="acct-r", occurred_at=base + timedelta(minutes=i), amount_minor=1000 + i)
    publish(stack)
    consume(features, stack, 5)
    probe = base + timedelta(hours=1)
    before = stack.store.history(stack.merchants[0], "acct-r", probe, 100).history
    assert len(before) == 5
    stack.redis.flushdb()  # atomic loss, as in a restart without persistence (test-only database)
    redis_app = stack.make_app(feature_source="redis")
    fallback = stack.post(redis_app, account_id="acct-r", occurred_at=probe)
    assert fallback["model_assessment"]["fallback_reason"] == "FEATURE_STORE_NOT_INITIALIZED"
    totals = advance_watermarks(stack)  # worker notices the missing marker and rebuilds
    assert totals["rebuilds"] == 1
    after = stack.store.history(stack.merchants[0], "acct-r", probe, 100).history
    assert sorted(before, key=lambda p: (p.occurred_at, p.amount_minor)) == sorted(
        after, key=lambda p: (p.occurred_at, p.amount_minor))


def test_feature_apply_is_atomic_and_deduplicated(stack):
    moment = datetime.now(UTC)
    with ThreadPoolExecutor(16) as pool:
        outcomes = list(pool.map(lambda _: stack.store.apply(stack.merchants[0], "acct-d", "txn-1", moment, 100,
                                                             "retail"), range(16)))
    assert sorted(outcomes) == ["applied"] + ["duplicate"] * 15
    meta = stack.store.account_meta(stack.merchants[0], "acct-d")
    assert (meta["applied"], meta["duplicates"]) == ("1", "15")


def test_late_event_retention_policy(stack):
    store, merchant = stack.store, stack.merchants[0]
    newest = datetime(2026, 6, 1, tzinfo=UTC)
    assert store.apply(merchant, "acct-l", "t-new", newest, 100, "retail") == "applied"
    within = newest - timedelta(days=30)  # inside 30 days + late margin
    assert store.apply(merchant, "acct-l", "t-late", within, 100, "retail") == "late_applied"
    too_old = newest - timedelta(days=60)
    assert store.apply(merchant, "acct-l", "t-old", too_old, 100, "retail") == "late_dropped"
    meta = store.account_meta(merchant, "acct-l")
    assert int(meta["trimmed_before"]) == int(newest.timestamp()) - store.horizon_seconds
    # Servable only while the 30-day window starts at or after trimmed_before, i.e. for
    # transactions no older than the account's newest event minus the 7-day late margin.
    history = store.history(merchant, "acct-l", newest - timedelta(days=5), 100)
    assert window_start(newest - timedelta(days=5)) >= history.trimmed_before
    assert window_start(newest - timedelta(days=10)) < history.trimmed_before


def window_start(moment):
    return int(moment.timestamp()) - 30 * 86400


def test_redis_keys_are_merchant_scoped(stack):
    store, moment = stack.store, datetime.now(UTC)
    store.apply(stack.merchants[0], "shared", "t-a", moment - timedelta(minutes=5), 100, "retail")
    store.apply(stack.merchants[1], "shared", "t-b1", moment - timedelta(minutes=4), 200, "retail")
    store.apply(stack.merchants[1], "shared", "t-b2", moment - timedelta(minutes=3), 300, "retail")
    assert [p.amount_minor for p in store.history(stack.merchants[0], "shared", moment, 10).history] == [100]
    assert sorted(p.amount_minor for p in store.history(stack.merchants[1], "shared", moment, 10).history) == [200, 300]
    assert all(stack.merchants[0] in key.decode() for key in stack.redis.scan_iter(
        match=f"{stack.streaming.feature_store_prefix}:{{{stack.merchants[0]}|*"))


def test_concurrent_same_account_transactions(stack):
    """Documents the limitation: concurrent same-account requests are not serialized."""
    app = stack.make_app()
    base = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=30)
    moments = [base + timedelta(seconds=i) for i in range(8)]
    with ThreadPoolExecutor(8) as pool:
        bodies = list(pool.map(lambda m: stack.post(app, account_id="acct-c", occurred_at=m, amount_minor=100000),
                               moments))
    events = {str(r["transaction_id"]): r["payload"] for r in stack.query(
        "SELECT transaction_id, payload FROM outbox_events WHERE merchant_id = %s", (stack.merchants[0],))}
    for index, body in enumerate(bodies):
        seen = events[body["transaction_id"]]["model_features"]["prior_count_1h"]
        assert seen <= index  # never overcounts; may undercount earlier-occurring concurrent requests
    publish(stack)
    consume(cases, stack, 8)
    consume(features, stack, 8)
    assert len(cases_for(stack)) == 8  # exactly one case per qualifying transaction
    assert len(stack.store.history(stack.merchants[0], "acct-c", base + timedelta(minutes=5), 100).history) == 8
    assert set(NUMERIC_FEATURES) == set(events[bodies[0]["transaction_id"]]["model_features"])


def test_redis_loss_while_events_arrive_rebuilds_and_catches_up(stack):
    stop, errors = threading.Event(), {}

    def capture(name, target):
        def run():
            try:
                target(stack.streaming, stop)
            except Exception as error:  # noqa: BLE001 - reported in the assertion below
                errors[name] = error
        return threading.Thread(target=run, name=name, daemon=True)  # a stuck client call must not hang pytest

    publisher_thread = capture("publisher", publisher.run)
    worker_thread = capture("feature_worker", features.run)
    publisher_thread.start()
    worker_thread.start()
    reached = False
    try:
        app = stack.make_app(model_bundle_path=None)
        base = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
        for i in range(60):
            stack.post(app, account_id=f"acct-{i % 5}", occurred_at=base + timedelta(seconds=10 * i))
            if i == 30:
                # Redis loses everything at once (like a restart without persistence) while
                # traffic and consumption continue. TEST_REDIS_URL is a test-only database.
                stack.redis.flushdb()
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            applied = sum(int(stack.store.account_meta(stack.merchants[0], f"acct-{a}").get("applied", 0))
                          for a in range(5))
            if our_pending(stack) == 0 and stack.store.marker() and applied >= 60:
                reached = True
                break
            if errors:
                break
            time.sleep(0.5)
    finally:
        stop.set()
        publisher_thread.join(30)
        worker_thread.join(30)
    assert not publisher_thread.is_alive() and not worker_thread.is_alive(), "a consumer thread did not stop in 30 s"
    assert reached and not errors, (
        f"pipeline did not catch up: errors={errors!r}, unpublished={our_pending(stack)}, marker={stack.store.marker()}, "
        f"publisher alive={publisher_thread.is_alive()}, worker alive={worker_thread.is_alive()}")
    marker = stack.store.marker()
    assert marker is not None and marker["rows"] >= 31  # rebuilt from PostgreSQL after the loss
    probe = base + timedelta(hours=2)
    rows = stack.query("SELECT account_id, occurred_at, request FROM transactions WHERE merchant_id = %s",
                       (stack.merchants[0],))
    for account in range(5):
        expected = sorted((r["occurred_at"], r["request"]["amount_minor"]) for r in rows
                          if r["account_id"] == f"acct-{account}")
        found = sorted((p.occurred_at, p.amount_minor)
                       for p in stack.store.history(stack.merchants[0], f"acct-{account}", probe, 100).history)
        assert found == expected  # nothing lost, nothing doubled


def test_freshness_with_idle_partitions_and_delayed_worker(stack):
    app = stack.make_app()
    now = datetime.now(UTC).replace(microsecond=0)
    stack.post(app, account_id="busy", occurred_at=now - timedelta(minutes=5))  # one key -> one partition
    publish(stack)
    consume(features, stack, 1)
    advance_watermarks(stack)
    watermarks = stack.redis.hgetall(f"{stack.streaming.feature_store_prefix}:watermark")
    assert sorted(int(k) for k in watermarks) == list(range(PARTITIONS))  # idle partitions report too
    assert min(int(v) for v in watermarks.values()) > (time.time() - 60) * 1000
    redis_app = stack.make_app(feature_source="redis")
    assert stack.post(redis_app, account_id="busy", occurred_at=now)["model_assessment"]["status"] == "scored"

    # Delayed worker: an event is published but not applied yet.
    stack.post(app, account_id="busy", occurred_at=now + timedelta(seconds=1))
    publish(stack)
    delayed = stack.post(redis_app, account_id="busy", occurred_at=now + timedelta(seconds=2))
    assert delayed["model_assessment"]["fallback_reason"] == "FEATURE_PIPELINE_BEHIND"
    other = stack.post(redis_app, account_id="quiet", occurred_at=now + timedelta(seconds=2))
    assert other["model_assessment"]["status"] == "scored"  # accounts without unapplied events stay usable

    # A worker delayed beyond the lag limit makes every account stale, never zero activity.
    for partition in range(PARTITIONS):
        stack.store.set_watermark(partition, int((time.time() - 120) * 1000))
    late = stack.post(redis_app, account_id="quiet", occurred_at=datetime.now(UTC))
    assert late["model_assessment"]["fallback_reason"] == "FEATURE_SNAPSHOT_BEHIND_EVENT"
    assert late["model_assessment"]["fraud_probability"] is None


def test_idle_partitions_stay_fresh_while_other_partitions_are_busy(stack):
    # Regression: watermarks of idle partitions must advance even when the worker never
    # sees an empty poll because another partition receives continuous traffic.
    stop = threading.Event()
    # Daemon threads: one run hung at interpreter exit on a feature-worker thread blocked in a synchronous
    # offset commit (see docs/STATUS.md, Phase 7); the assertion below reports that instead.
    threads = [threading.Thread(target=publisher.run, args=(stack.streaming, stop), daemon=True),
               threading.Thread(target=features.run, args=(stack.streaming, stop), daemon=True)]
    for thread in threads:
        thread.start()
    try:
        app = stack.make_app(model_bundle_path=None)
        base = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
        started = time.time()
        for i in range(80):  # one account, so one busy partition, for several seconds
            stack.post(app, account_id="hot", occurred_at=base + timedelta(seconds=i))
            time.sleep(0.05)
        watermarks = {int(k): int(v) for k, v in
                      stack.redis.hgetall(f"{stack.streaming.feature_store_prefix}:watermark").items()}
    finally:
        stop.set()
        for thread in threads:
            thread.join(30)
    assert not any(thread.is_alive() for thread in threads), "a streaming thread did not stop within 30 s of stop"
    assert sorted(watermarks) == list(range(PARTITIONS))
    assert min(watermarks.values()) > started * 1000  # every partition reported during the traffic


def test_disposition_feedback_goes_to_its_own_topic(stack):
    from app import cases as case_logic
    from streaming.kafka import ensure_topic

    stack.streaming.kafka_feedback_topic = stack.streaming.kafka_topic + "-feedback"
    ensure_topic(stack.streaming, topic=stack.streaming.kafka_feedback_topic)
    app = stack.make_app(model_bundle_path=None)
    stack.post(app, amount_minor=100000)  # rule review -> case
    database = Database(stack.streaming)
    try:
        cases.reconcile(database.get(), stack.merchants[0])
        case_id = stack.query("SELECT id FROM review_cases WHERE merchant_id=%s", (stack.merchants[0],))[0]["id"]
        with connect(stack.base) as connection:
            actor = {"type": "analyst", "merchant_id": stack.merchants[0], "role": "analyst",
                     "issuer": "https://idp.risklens.test", "subject": "sub-1", "email": "ana@risklens.test",
                     "individual_identity": "ana@risklens.test"}
            case_logic.apply_disposition(connection, stack.merchants[0], case_id, "confirm_fraud", 1, None,
                                         actor=actor, actor_label="analyst:ana@risklens.test")
    finally:
        database.close()
    publish(stack)
    decided = read_topic(stack, 1)
    assert [dict(m.headers())["event_type"].decode() for m in decided] == ["transaction.decided"]
    feedback = Consumer({"bootstrap.servers": stack.streaming.kafka_bootstrap_servers, "group.id": uuid4().hex,
                         "auto.offset.reset": "earliest"})
    feedback.subscribe([stack.streaming.kafka_feedback_topic])
    message, deadline = None, time.monotonic() + 30
    while message is None and time.monotonic() < deadline:
        candidate = feedback.poll(0.5)
        if candidate is not None and not candidate.error():
            message = candidate
    feedback.close()
    AdminClient({"bootstrap.servers": stack.streaming.kafka_bootstrap_servers}).delete_topics(
        [stack.streaming.kafka_feedback_topic])
    event = json.loads(message.value())
    assert (event["event_type"], event["action"], event["current"]["analyst_disposition"]) == (
        "case.disposition_changed", "confirm_fraud", "confirmed_fraud")
    assert event["actor"]["individual_identity"] == "ana@risklens.test"
    assert message.key() == partition_key(stack.merchants[0], "acct-1")
    assert our_pending(stack) == 0


# ---- Phase 6: metrics against real Kafka (isolated topic and consumer group per test) -------------


def sample(name, labels):
    from prometheus_client import REGISTRY

    return REGISTRY.get_sample_value(name, labels) or 0.0


def test_consumer_lag_metric_tracks_unread_messages(stack, monkeypatch):
    from streaming import consumer as consumer_module

    monkeypatch.setattr(consumer_module, "LAG_INTERVAL_SECONDS", 0.0)  # measure on every loop iteration
    app = stack.make_app()
    for _ in range(6):
        stack.post(app)
    publish(stack)
    lag = {"consumer": "case_consumer"}
    processed_before = sample("risklens_consumer_messages_total", {"consumer": "case_consumer", "result": "processed"})
    consume(cases, stack, 2)
    # Measured before polling the second message: 6 published, 1 consumed and committed.
    assert sample("risklens_consumer_lag_messages", lag) == 5
    assert sample("risklens_consumer_messages_total",
                  {"consumer": "case_consumer", "result": "processed"}) == processed_before + 2
    consume(cases, stack, 4)
    # Then drain: with idle polls the loop keeps measuring after the last message.
    stop = threading.Event()
    cases.run(stack.streaming, stop, idle_exit_polls=3)
    assert sample("risklens_consumer_lag_messages", lag) == 0


def test_publication_failures_are_counted_and_retried(stack):
    from confluent_kafka import Producer as KafkaProducer

    from streaming.kafka import producer_config

    app = stack.make_app()
    for _ in range(3):
        stack.post(app)
    assert our_pending(stack) == 3
    # A topic that does not exist (auto-creation is off): delivery fails within the short timeout.
    missing = stack.streaming.model_copy(update={"kafka_topic": f"missing-{uuid4().hex[:12]}",
                                                 "kafka_delivery_timeout_ms": 3000})
    failed_before = sample("risklens_outbox_publish_failures_total", {"event_type": "transaction.decided"})
    result = publisher.publish_batch(missing, KafkaProducer(producer_config(missing)))
    assert result.published == 0 and result.failed >= 3
    assert sample("risklens_outbox_publish_failures_total",
                  {"event_type": "transaction.decided"}) >= failed_before + 3
    rows = stack.query("SELECT publish_attempts, last_publish_error, published_at FROM outbox_events "
                       "WHERE merchant_id = ANY(%s)", (stack.merchants,))
    assert all(r["publish_attempts"] == 1 and r["last_publish_error"] and r["published_at"] is None for r in rows)
    published_before = sample("risklens_outbox_published_total", {"event_type": "transaction.decided"})
    publish(stack)  # the real topic: the same rows are retried and published
    assert our_pending(stack) == 0
    assert sample("risklens_outbox_published_total", {"event_type": "transaction.decided"}) >= published_before + 3


# ---- Fault injection: dependency timeouts in housekeeping -------------------------------------


def test_watermark_lookup_timeouts_do_not_stop_the_feature_worker(stack, monkeypatch):
    """Reproduces a CI failure seen under host load: the high-watermark lookup timed out inside the
    idle tick and the KafkaException escaped the consumer loop, killing the feature worker (in tests
    nothing restarts it). Now the tick is skipped, counted, and the watermark left unchanged."""
    from confluent_kafka import KafkaError, KafkaException

    failures = {"left": 3}

    created = {"admins": 0}

    class SlowBrokerAdmin(features.AdminClient):
        def __init__(self, *args, **kwargs):
            created["admins"] += 1
            super().__init__(*args, **kwargs)

        def list_offsets(self, *args, **kwargs):
            if failures["left"] > 0:
                failures["left"] -= 1
                raise KafkaException(KafkaError(KafkaError._TIMED_OUT, "Failed to list offsets"))
            return super().list_offsets(*args, **kwargs)

    monkeypatch.setattr(features, "AdminClient", SlowBrokerAdmin)
    app = stack.make_app()
    for i in range(3):
        stack.post(app, account_id=f"acct-{i}")
    publish(stack)
    totals = advance_watermarks(stack)  # fails with diagnostics if the worker died
    assert failures["left"] == 0 and totals["watermark_tick_failures"] >= 1
    assert created["admins"] >= 2  # a failed lookup discards the admin client (stale metadata)
    # The same worker applied all three events despite the skipped ticks.
    history = sum(len(stack.store.history(stack.merchants[0], f"acct-{i}", datetime.now(UTC) + timedelta(minutes=1),
                                          100).history) for i in range(3))
    assert history == 3


def test_watermark_tick_makes_no_offset_requests_on_the_consumer_connection(stack):
    """Phase 7 reliability check: after a 10 s Kafka pause, per-partition uncached
    get_watermark_offsets calls on the consumer (queued behind its fetch long-polls) every second
    under traffic cut the feature worker to about one message per 4 s. The tick now reads high
    watermarks with one admin request and uses only the consumer's local position."""
    from streaming.features import FeatureWorker

    app = stack.make_app()
    stack.post(app, account_id="acct-1")
    publish(stack)
    consume(features, stack, 1)

    class NoOffsetRequests:
        def __init__(self, real):
            self.real = real

        def assignment(self):
            return self.real.assignment()

        def position(self, partitions):
            return self.real.position(partitions)

        def committed(self, partitions, timeout):
            return self.real.committed(partitions, timeout=timeout)

        def get_watermark_offsets(self, *args, **kwargs):
            raise AssertionError("uncached offset request on the consumer's connection")

    real = Consumer({"bootstrap.servers": stack.streaming.kafka_bootstrap_servers,
                     "group.id": stack.streaming.feature_consumer_group, "enable.auto.commit": False})
    real.assign([TopicPartition(stack.streaming.kafka_topic, p) for p in range(PARTITIONS)])
    worker = FeatureWorker(stack.streaming, stack.store, None)
    stack.redis.delete(f"{stack.streaming.feature_store_prefix}:watermark")
    try:
        worker.on_tick(NoOffsetRequests(real))
    finally:
        real.close()
    assert worker.tick_failures == 0
    assert sorted(watermarks_ms(stack)) == list(range(PARTITIONS))  # every caught-up partition reported


def test_watermark_tick_with_redis_down_leaves_watermarks_unchanged():
    """Unit level: a Redis error during housekeeping is counted and nothing is written."""
    import redis as redis_module

    from streaming.features import FeatureWorker

    class DownStore:
        writes = 0

        def marker(self):
            raise redis_module.ConnectionError("down")

        def set_watermark(self, *_):
            DownStore.writes += 1

    worker = FeatureWorker(None, DownStore(), None)
    worker.on_tick(consumer=None)
    assert worker.tick_failures == 1 and DownStore.writes == 0

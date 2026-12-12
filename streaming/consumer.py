"""Shared Kafka consumer loop with commit-after-success semantics.

For each message: handle it (the handler's database and/or Redis work must be complete
and durable when it returns), then commit that message's offset. Commits are asynchronous
(Phase 7: a synchronous commit hung indefinitely once the group coordinator was lost); a
crash or a failed commit after the handler causes redelivery, and handlers are idempotent.
A consumer whose group coordinator stays unreachable raises ConsumerStalled so the caller
recreates it (see GroupHealth).

EventError (permanent: malformed, unsupported, tenant mismatch) is dead-lettered in
PostgreSQL and its offset committed, so it cannot block the partition. Transient errors
(database or Redis unavailable) are retried in place with backoff, without committing.
"""

import contextlib
import json
import logging
import threading
import time

import psycopg
import redis
from confluent_kafka import Consumer, KafkaError, KafkaException

from observability import metrics as obs
from streaming.kafka import EventError, consumer_config

log = logging.getLogger("risklens.consumer")
TRANSIENT = (psycopg.OperationalError, redis.ConnectionError, redis.TimeoutError)


class Database:
    """One reconnecting PostgreSQL connection for a consumer process."""

    def __init__(self, settings):
        self.settings = settings
        self.connection = None

    def get(self):
        if self.connection is None or self.connection.closed:
            from psycopg.rows import dict_row

            self.connection = psycopg.connect(
                self.settings.database_url, connect_timeout=self.settings.db_connect_timeout,
                options=f"-c statement_timeout={self.settings.db_statement_timeout_ms}", row_factory=dict_row,
                autocommit=True,
            )
        return self.connection

    def reset(self):
        if self.connection is not None:
            with contextlib.suppress(Exception):  # closing an already broken connection
                self.connection.close()
        self.connection = None

    def close(self):
        self.reset()

LAG_INTERVAL_SECONDS = 5.0  # watermark queries are network calls; do not run them per message
STATS_INTERVAL_MS = 5000


class ConsumerStalled(Exception):
    """The group coordinator stayed unreachable; the caller recreates the consumer."""


class GroupHealth:
    """Consumer-group state from librdkafka statistics (served during poll).

    Phase 7 reliability check: after Kafka was paused for 10 s, both consumers' group sessions timed
    out "without a successful response from the group coordinator (broker -1)" and their coordinator
    requests then stayed queued indefinitely. The processes never raised, so nothing restarted them,
    and they stopped consuming. A new consumer instance recovers, so a consumer whose group state is
    not "up" for longer than the limit is abandoned and recreated."""

    def __init__(self, limit_seconds: float):
        self.limit_ms = limit_seconds * 1000
        self.state, self.state_age_ms = None, 0

    def on_stats(self, raw: str):
        try:
            group = json.loads(raw).get("cgrp") or {}
        except ValueError:
            return
        self.state, self.state_age_ms = group.get("state"), group.get("stateage", 0)

    def lost(self) -> bool:
        return self.state is not None and self.state != "up" and self.state_age_ms > self.limit_ms

def dead_letter(database: Database, name: str, message, error: Exception):
    connection = database.get()
    raw = message.value().decode(errors="replace")[:20000] if message.value() else None
    connection.execute(
        "INSERT INTO consumer_dead_letters (consumer, topic, kafka_partition, kafka_offset, error, raw_value) "
        "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
        (name, message.topic(), message.partition(), message.offset(), str(error)[:1000], raw),
    )


def run_consumer(name: str, settings, group_id: str, handler, stop: threading.Event, database: Database, *,
                 on_tick=None, tick_seconds: float = 1.0, before_commit=None, idle_exit_polls: int | None = None,
                 max_messages: int | None = None) -> dict:
    """Consume settings.kafka_topic until stopped.

    `on_tick(consumer)` runs whenever a poll returns nothing and at least every
    `tick_seconds` while messages keep arriving, so per-partition housekeeping (such as
    caught-up watermarks for idle partitions) also happens under sustained traffic.
    `before_commit(message)` is a test hook that runs after the handler succeeded and
    before the offset commit."""
    label = obs.bounded(name, obs.CONSUMERS)
    health = GroupHealth(getattr(settings, "consumer_coordinator_timeout_seconds", 90))

    def committed(error, partitions):
        # Asynchronous commits: a commit that never completes cannot block consumption (a synchronous
        # commit hung indefinitely when the coordinator was lost). A failed or lost commit only means
        # redelivery, which every handler deduplicates by event ID.
        if error is not None:
            obs.COMMIT_FAILURES.labels(label).inc()
            log.warning("Offset commit failed (%s); the messages will be redelivered and deduplicated", error)

    config = {**consumer_config(settings, group_id), "statistics.interval.ms": STATS_INTERVAL_MS,
              "stats_cb": health.on_stats, "on_commit": committed}
    consumer = Consumer(config)
    consumer.subscribe([settings.kafka_topic])
    totals = {"processed": 0, "dead_lettered": 0, "retries": 0}
    idle = 0
    last_tick = time.monotonic()
    last_lag = 0.0
    try:
        while not stop.is_set():
            if health.lost():
                obs.CONSUMER_RECREATED.labels(label).inc()
                raise ConsumerStalled(f"group coordinator not reachable for {health.state_age_ms / 1000:.0f} s "
                                      f"(state {health.state}); recreating the consumer")
            if time.monotonic() - last_lag >= LAG_INTERVAL_SECONDS:
                last_lag = time.monotonic()
                try:
                    lag = obs.consumer_lag(consumer)
                    if lag is not None:
                        obs.CONSUMER_LAG.labels(label).set(lag)
                except KafkaException:
                    log.warning("Could not read consumer lag", exc_info=True)
            message = consumer.poll(settings.consumer_poll_seconds)
            if on_tick is not None and (message is None or time.monotonic() - last_tick >= tick_seconds):
                on_tick(consumer)
                last_tick = time.monotonic()
            if message is None:
                idle += 1
                if idle_exit_polls is not None and idle >= idle_exit_polls:
                    break
                continue
            if message.error():
                if message.error().code() == KafkaError._PARTITION_EOF:
                    continue
                if message.error().fatal():
                    raise KafkaException(message.error())
                log.warning("Kafka error: %s", message.error())
                continue
            idle = 0
            backoff = 0.2
            while True:
                try:
                    handler(message)
                    break
                except EventError as error:
                    log.warning("Dead-lettering %s[%d]@%d: %s", message.topic(), message.partition(),
                                message.offset(), error)
                    dead_letter(database, name, message, error)
                    totals["dead_lettered"] += 1
                    obs.CONSUMER_MESSAGES.labels(label, "dead_lettered").inc()
                    break
                except TRANSIENT:
                    log.warning("Transient failure; retrying in %.1fs", backoff, exc_info=True)
                    database.reset()
                    totals["retries"] += 1
                    obs.CONSUMER_MESSAGES.labels(label, "retry").inc()
                    if stop.wait(backoff):
                        return totals  # stop without committing: the message will be redelivered
                    backoff = min(backoff * 2, 30)
            if before_commit is not None:
                before_commit(message)
            consumer.commit(message=message, asynchronous=True)
            totals["processed"] += 1
            obs.CONSUMER_MESSAGES.labels(label, "processed").inc()
            if max_messages is not None and totals["processed"] >= max_messages:
                break
    finally:
        consumer.close()  # auto-commit is off, so closing never commits offsets
    return totals

"""Consumer-group health (Phase 7): no Kafka needed; the librdkafka consumer is replaced by a fake."""

import json
import threading
from types import SimpleNamespace

import pytest

from streaming import consumer as consumer_module
from streaming.consumer import ConsumerStalled, GroupHealth, run_consumer


def stats(state, age_ms):
    return json.dumps({"cgrp": {"state": state, "stateage": age_ms}})


def test_group_health_flags_only_a_long_lost_coordinator():
    health = GroupHealth(limit_seconds=90)
    assert not health.lost()  # no statistics yet
    health.on_stats(stats("up", 600_000))
    assert not health.lost()
    health.on_stats(stats("wait-coord", 30_000))  # a normal rebalance or a short outage
    assert not health.lost()
    health.on_stats(stats("wait-coord", 91_000))
    assert health.lost()
    health.on_stats("not json")  # ignored, state kept
    assert health.lost()


class FakeConsumer:
    """Serves the statistics callback from poll(), as librdkafka does; never returns messages."""

    def __init__(self, config):
        self.config, self.closed, self.commits = config, False, []

    def subscribe(self, topics):
        pass

    def poll(self, timeout):
        self.config["stats_cb"](stats("wait-coord", 120_000))  # and no message (None)

    def assignment(self):
        return []

    def close(self):
        self.closed = True


def test_a_consumer_whose_coordinator_stays_lost_is_abandoned(monkeypatch):
    made = []
    monkeypatch.setattr(consumer_module, "Consumer", lambda config: made.append(FakeConsumer(config)) or made[-1])
    settings = SimpleNamespace(kafka_bootstrap_servers="unused:9092", kafka_topic="t", consumer_poll_seconds=0.01,
                               consumer_coordinator_timeout_seconds=90)
    with pytest.raises(ConsumerStalled, match="group coordinator not reachable"):
        run_consumer("case_consumer", settings, "g", lambda message: None, threading.Event(), None)
    assert made[0].closed  # closed so a new instance can take over
    # Commits are asynchronous, with failures reported through on_commit.
    assert made[0].config["on_commit"] is not None and made[0].config["statistics.interval.ms"] == 5000

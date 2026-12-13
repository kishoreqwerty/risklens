"""Prometheus metrics for RiskLens processes (Phase 6).

Every process exposes its metrics on its own port when METRICS_PORT is set (unset by default, so
default startup is unchanged). Labels are bounded enumerations only: never merchant, account,
case, job or transaction IDs, credentials, prompts or free text. Values that are not in a known
set are reported as "other".

Kinds of numbers, kept apart on purpose:
- counters/histograms describe activity of *this process since it started*;
- `DatabaseCollector` gauges are read from the job database at scrape time (backlog, queue age,
  job outcomes, version mismatches, per-call token records), so they survive restarts;
- `LedgerCollector` gauges are the live ledger's charged tokens by basis (reported provider usage,
  conservative full-reservation charges, historical carry-over), reserved tokens and limit.
Token counts from the fake provider are estimates (len/4); they are labelled basis="estimated"
and provider_class="fake", never mixed with live usage. Cost is exported only as an estimate
from configured prices, and only for live runs.
"""

import logging
import os
import re

from prometheus_client import REGISTRY, Counter, Gauge, Histogram, start_http_server
from prometheus_client.core import GaugeMetricFamily

log = logging.getLogger("risklens.metrics")

LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10)
JOB_BUCKETS = (0.1, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600)

DECISIONS_ = ("allow", "review", "block")
MODEL_STATUSES = ("scored", "unavailable", "stale_features", "invalid_features", "none")
JOB_KINDS = ("investigation", "question")
JOB_STATUSES = ("queued", "running", "completed", "incomplete", "failed")
EVENT_TYPES = ("transaction.decided", "case.disposition_changed")
CODE = re.compile(r"^[A-Z][A-Z0-9_]{0,59}$")

HTTP_REQUESTS = Counter("risklens_http_requests_total", "API requests by route template and status class",
                        ["method", "route", "status_class"])
HTTP_DURATION = Histogram("risklens_http_request_duration_seconds", "API request latency by route template",
                          ["method", "route"], buckets=LATENCY_BUCKETS)
# Requests refused by the HTTP limits (Phase 7): reason is body_too_large (413) or rate_limited (429).
HTTP_LIMITED = Counter("risklens_http_limited_total", "API requests refused by a size or rate limit", ["reason"])
# Candidate (shadow) model results per transaction (Phase 7): scored, error, invalid_features, not_scored,
# unavailable. Never affects decisions.
CANDIDATE_SCORES = Counter("risklens_candidate_scores_total", "Candidate model shadow scoring results", ["status"])
# New investigation/question jobs refused because a queue was full (Phase 7); scope is merchant or total.
JOBS_QUEUE_FULL = Counter("risklens_investigation_jobs_queue_full_total",
                          "New investigation or question jobs refused because the queue was full", ["kind", "scope"])
DECISIONS = Counter("risklens_decisions_total", "New decisions (idempotent replays excluded)",
                    ["decision", "model_status", "fallback_reason"])
SHADOW_FEATURES = Counter("risklens_shadow_features_total", "Shadow feature-source results (never used to decide)",
                          ["source", "status"])

INVESTIGATION_RUNS = Counter("risklens_investigation_runs_total", "Jobs finished by this worker",
                             ["kind", "provider_class", "status", "reason"])
INVESTIGATION_DURATION = Histogram("risklens_investigation_duration_seconds", "Job execution time in the worker",
                                   ["kind", "provider_class", "status"], buckets=JOB_BUCKETS)
QUEUE_WAIT = Histogram("risklens_investigation_queue_wait_seconds", "Time from job creation to first claim",
                       ["kind"], buckets=JOB_BUCKETS)
JOBS_REFUSED = Counter("risklens_investigation_jobs_refused_total",
                       "Waiting jobs this worker refused (reported once per job)", ["reason"])
PROVIDER_CALLS = Counter("risklens_provider_calls_total", "Model provider calls", ["provider_class", "outcome"])
PROVIDER_LATENCY = Histogram("risklens_provider_call_duration_seconds", "Model provider call latency",
                             ["provider_class"], buckets=LATENCY_BUCKETS + (30, 60))
PROVIDER_TOKENS = Counter("risklens_provider_tokens_total",
                          "Tokens per provider call: basis=reported (provider usage) or estimated (fake provider)",
                          ["provider_class", "direction", "basis"])
LEDGER_UNAVAILABLE = Counter("risklens_live_ledger_unavailable_total",
                             "Live-ledger operations that failed because the ledger was unreachable", ["operation"])

OUTBOX_PUBLISHED = Counter("risklens_outbox_published_total", "Outbox events acknowledged by Kafka", ["event_type"])
OUTBOX_FAILED = Counter("risklens_outbox_publish_failures_total", "Outbox events that failed to publish",
                        ["event_type"])
OUTBOX_BATCH_ERRORS = Counter("risklens_outbox_batch_errors_total", "Publish batches that raised (all rows retried)")
CONSUMER_MESSAGES = Counter("risklens_consumer_messages_total", "Consumer message handling",
                            ["consumer", "result"])
CONSUMER_LAG = Gauge("risklens_consumer_lag_messages", "High watermark minus position, summed over assigned "
                     "partitions", ["consumer"])
CONSUMER_RECREATED = Counter("risklens_consumer_recreated_total",
                             "Consumers abandoned and recreated because their group coordinator stayed lost",
                             ["consumer"])
COMMIT_FAILURES = Counter("risklens_consumer_commit_failures_total",
                          "Asynchronous offset commits that failed (messages are redelivered and deduplicated)",
                          ["consumer"])
WATERMARK_TICK_FAILURES = Counter(
    "risklens_feature_watermark_tick_failures_total",
    "Watermark housekeeping ticks skipped because Kafka or Redis did not answer (watermark left unchanged)",
    ["dependency"])
CONSUMERS = ("case_consumer", "feature_worker")  # the CONSUMER names in streaming/cases.py and features.py


def consumer_lag(consumer) -> int | None:
    """Unread messages on the consumer's assigned partitions: high watermark minus the next offset to
    read. That offset is the consumer's position; before it has read a partition, the group's committed
    offset; with neither (a new group, auto.offset.reset=earliest), the low watermark.
    None when nothing is assigned."""
    assignment = consumer.assignment()
    if not assignment:
        return None
    committed = None
    total = 0
    for tp in consumer.position(assignment):
        # Cached: the high watermark from the latest fetch response, no broker request. Uncached
        # lookups queue behind the consumer's fetch long-polls and stalled consumption after a Kafka
        # outage (Phase 7 reliability check). A metric may be slightly stale; scoring never uses it.
        low, high = consumer.get_watermark_offsets(tp, cached=True)
        if high < 0:  # not fetched yet: unknown, not zero
            continue
        offset = tp.offset
        if offset < 0:
            if committed is None:
                committed = {(c.topic, c.partition): c.offset for c in consumer.committed(assignment, timeout=2)}
            offset = committed.get((tp.topic, tp.partition), -1)
        if offset < 0:
            offset = low
        total += max(high - offset, 0)
    return total


def bounded(value, allowed, other="other") -> str:
    return value if value in allowed else other


def code(value) -> str:
    """Application reason codes (e.g. OK, PROVIDER_TIMEOUT) are a closed set; anything else is 'other'."""
    return value if isinstance(value, str) and CODE.match(value) else "other"


def status_class(status: int) -> str:
    return f"{status // 100}xx" if 100 <= status < 600 else "other"


def provider_class(name, live) -> str:
    if live:
        return "live"
    return "fake" if name == "fake" else ("none" if not name else "other")


_server_port: int | None = None


def start_server_from_env() -> int | None:
    """Start the metrics HTTP listener once per process if METRICS_PORT is set. Returns the port or None."""
    global _server_port
    value = os.getenv("METRICS_PORT", "").strip()
    if not value:
        return None
    if _server_port is None:
        _server_port = int(value)
        start_http_server(_server_port, addr=os.getenv("METRICS_ADDR", "0.0.0.0"))
        log.info("Prometheus metrics on port %d", _server_port)
    return _server_port


def record_decision(decision: dict, shadow: dict | None = None) -> None:
    assessment = decision.get("model_assessment") or {}
    DECISIONS.labels(bounded(decision.get("decision"), DECISIONS_),
                     bounded(assessment.get("status") or "none", MODEL_STATUSES),
                     code(assessment["fallback_reason"]) if assessment.get("fallback_reason") else "none").inc()
    if shadow:
        SHADOW_FEATURES.labels(bounded(shadow.get("source"), ("redis", "postgres")),
                               bounded(shadow.get("status"), ("fresh", "stale", "invalid", "unavailable"))).inc()


def record_provider_call(name, live, outcome, latency_ms, input_tokens, output_tokens) -> None:
    pclass = provider_class(name, live)
    PROVIDER_CALLS.labels(pclass, code(str(outcome).upper()).lower() if outcome else "other").inc()
    PROVIDER_LATENCY.labels(pclass).observe(max(latency_ms or 0, 0) / 1000)
    basis = "reported" if live else "estimated"
    for direction, tokens in (("input", input_tokens), ("output", output_tokens)):
        if tokens is not None:
            PROVIDER_TOKENS.labels(pclass, direction, basis).inc(tokens)


PROVIDER_CLASS_SQL = ("CASE WHEN versions->>'provider' IS NULL THEN 'none' WHEN (versions->>'live')::boolean "
                      "THEN 'live' WHEN versions->>'provider' = 'fake' THEN 'fake' ELSE 'other' END")


class DatabaseCollector:
    """Gauges read from the job database at scrape time (all merchants aggregated; no IDs)."""

    def __init__(self, connect, versions: dict):
        self.connect = connect
        self.versions = versions

    def collect(self):
        up = GaugeMetricFamily("risklens_metrics_database_up", "1 if the job database could be read for metrics")
        try:
            families = list(self._families())
        except Exception:
            log.warning("Database metrics unavailable", exc_info=True)
            up.add_metric([], 0)
            yield up
            return
        up.add_metric([], 1)
        yield up
        yield from families

    def _families(self):
        with self.connect() as connection:
            connection.execute("SET statement_timeout = 2000")
            pending = GaugeMetricFamily("risklens_outbox_pending_events", "Unpublished outbox events", labels=["event_type"])
            oldest = GaugeMetricFamily("risklens_outbox_oldest_pending_age_seconds", "Age of the oldest unpublished "
                                       "event", labels=["event_type"])
            retrying = GaugeMetricFamily("risklens_outbox_retrying_events", "Unpublished events with at least one "
                                         "failed publish attempt", labels=["event_type"])
            for row in connection.execute(
                    "SELECT event_type, count(*) AS n, extract(epoch FROM now() - min(created_at)) AS age, "
                    "count(*) FILTER (WHERE publish_attempts > 0) AS retrying FROM outbox_events "
                    "WHERE published_at IS NULL GROUP BY 1").fetchall():
                label = [bounded(row["event_type"], EVENT_TYPES)]
                pending.add_metric(label, row["n"])
                oldest.add_metric(label, float(row["age"] or 0))
                retrying.add_metric(label, row["retrying"])
            yield from (pending, oldest, retrying)

            jobs = GaugeMetricFamily("risklens_investigation_jobs", "Jobs in the job database by state",
                                     labels=["kind", "status", "provider_class", "reason"])
            for row in connection.execute(
                    f"SELECT kind, status, {PROVIDER_CLASS_SQL} AS pclass, coalesce(status_reason, 'none') AS reason, "
                    "count(*) AS n FROM investigation_jobs GROUP BY 1, 2, 3, 4").fetchall():
                jobs.add_metric([bounded(row["kind"], JOB_KINDS), bounded(row["status"], JOB_STATUSES),
                                 row["pclass"], code(row["reason"]) if row["reason"] != "none" else "none"], row["n"])
            yield jobs

            queue = GaugeMetricFamily("risklens_investigation_queue_oldest_age_seconds", "Age of the oldest queued "
                                      "job", labels=["kind"])
            for row in connection.execute(
                    "SELECT kind, extract(epoch FROM now() - min(created_at)) AS age FROM investigation_jobs "
                    "WHERE status = 'queued' GROUP BY 1").fetchall():
                queue.add_metric([bounded(row["kind"], JOB_KINDS)], float(row["age"] or 0))
            yield queue

            from investigation.jobs import COMPATIBLE, LEGACY_REQUESTED, _compat_params

            mismatch = GaugeMetricFamily(
                "risklens_investigation_version_mismatch_jobs",
                "Jobs whose requested versions differ from this API's, or legacy unversioned questions, still waiting "
                "(waiting); or jobs that ran under other versions than requested (executed)", labels=["state"])
            row = connection.execute(
                "SELECT count(*) FILTER (WHERE status = 'queued' AND NOT " + COMPATIBLE + ") AS waiting, "
                "count(*) FILTER (WHERE status IN ('completed', 'incomplete', 'failed') AND versions ? 'agent_version' "
                f"AND coalesce(requested_versions, {LEGACY_REQUESTED}) ? 'agent_version' AND "
                f"(versions->>'agent_version' <> coalesce(requested_versions, {LEGACY_REQUESTED})->>'agent_version' "
                f"OR versions->>'prompt_version' <> coalesce(requested_versions, {LEGACY_REQUESTED})->>'prompt_version')"
                ") AS executed FROM investigation_jobs", _compat_params(self.versions)).fetchone()
            mismatch.add_metric(["waiting"], row["waiting"])
            mismatch.add_metric(["executed"], row["executed"])
            yield mismatch

            tokens = GaugeMetricFamily(
                "risklens_provider_tokens_recorded", "Tokens recorded per provider call in the job database "
                "(basis=estimated for the fake provider). Test cleanup can remove rows; the live ledger is "
                "authoritative for paid usage", labels=["provider_class", "direction", "basis"])
            charged = GaugeMetricFamily("risklens_provider_tokens_charged_recorded", "Copy of live charges recorded "
                                        "per call in the job database (the ledger is authoritative)")
            row = connection.execute(
                "SELECT coalesce(sum(input_tokens) FILTER (WHERE NOT live), 0) AS fi, "
                "coalesce(sum(output_tokens) FILTER (WHERE NOT live), 0) AS fo, "
                "coalesce(sum(input_tokens) FILTER (WHERE live), 0) AS li, "
                "coalesce(sum(output_tokens) FILTER (WHERE live), 0) AS lo, "
                "coalesce(sum(charged_tokens) FILTER (WHERE live), 0) AS lc FROM provider_calls").fetchone()
            tokens.add_metric(["fake", "input", "estimated"], row["fi"])
            tokens.add_metric(["fake", "output", "estimated"], row["fo"])
            tokens.add_metric(["live", "input", "reported"], row["li"])
            tokens.add_metric(["live", "output", "reported"], row["lo"])
            charged.add_metric([], row["lc"])
            yield from (tokens, charged)

            cost = GaugeMetricFamily("risklens_investigation_estimated_cost_usd", "Estimated cost of live jobs from "
                                     "configured prices (absent when prices are not configured); not a bill")
            row = connection.execute(
                "SELECT sum((usage->>'estimated_cost_usd')::numeric) AS usd FROM investigation_jobs "
                "WHERE usage ? 'estimated_cost_usd' AND usage->>'estimated_cost_usd' IS NOT NULL").fetchone()
            if row["usd"] is not None:
                cost.add_metric([], float(row["usd"]))
                yield cost


class LedgerCollector:
    """The live ledger's state (worker processes with a live provider only)."""

    def __init__(self, budget):
        self.budget = budget

    def collect(self):
        up = GaugeMetricFamily("risklens_live_ledger_up", "1 if the live ledger could be read")
        try:
            status = self.budget.status()
        except Exception:  # noqa: BLE001
            up.add_metric([], 0)
            yield up
            return
        up.add_metric([], 1)
        yield up
        charged = GaugeMetricFamily("risklens_live_ledger_charged_tokens", "Charged tokens by basis",
                                    labels=["basis"])
        for basis, value in status.get("charged_by_basis", {}).items():
            charged.add_metric([basis], value)
        yield charged
        for name, key, text in (("risklens_live_ledger_reserved_tokens", "reserved_tokens", ("Tokens reserved by "
                                 "in-flight or unsettled calls")),
                                ("risklens_live_ledger_limit_tokens", "limit", "Configured cumulative limit"),
                                ("risklens_live_ledger_remaining_tokens", "remaining", ("Limit minus charged and "
                                 "reserved")),
                                ("risklens_live_ledger_unsettled_calls", "unsettled_calls", "Calls not yet settled")):
            family = GaugeMetricFamily(name, text)
            family.add_metric([], status.get(key) or 0)
            yield family


_registered: set[str] = set()


def register_once(name: str, collector) -> None:
    """Register a scrape-time collector once per process (apps can be created many times in tests)."""
    if name not in _registered:
        REGISTRY.register(collector)
        _registered.add(name)

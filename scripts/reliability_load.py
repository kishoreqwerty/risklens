"""Reliability load driver (Phase 7). Runs inside the isolated stack started by
scripts/reliability_check.sh; never against the development stack.

Synthetic traffic only, fake providers only, no paid calls. Every phase is bounded by explicit
duration, concurrency and request-rate limits. Results are JSON files in --out.

    load      concurrent transaction submissions with duplicate retries; latency, throughput, errors,
              and a once-per-second backlog sample (unpublished outbox events, cases behind)
    drain     wait (bounded) until the outbox is empty, every review/block decision has its case and
              every feature partition reports a fresh watermark; records the recovery time
    feedback  analyst dispositions with concurrent duplicates; verifies the feedback topic gets exactly
              one event per applied change and the decision topic none
    jobs      duplicate investigation requests, then waits for the fake worker to finish them
    verify    end-to-end invariants over everything submitted so far

These are local measurements on a shared development machine. They are not production capacity.
"""

import argparse
import json
import os
import random
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import psycopg
from confluent_kafka import Consumer, TopicPartition
from psycopg.rows import dict_row

API = os.environ["RELIABILITY_API_URL"]
DB = os.environ["DATABASE_URL"]
KAFKA = os.environ["KAFKA_BOOTSTRAP_SERVERS"]
KEYS = json.loads(os.environ["MERCHANT_API_KEYS"])
MERCHANTS = sorted(KEYS)
DECIDED_TOPIC = os.environ.get("KAFKA_TOPIC", "risklens.transaction-decided")
FEEDBACK_TOPIC = os.environ.get("KAFKA_FEEDBACK_TOPIC", "risklens.case-feedback")
PARTITIONS = int(os.environ.get("KAFKA_TOPIC_PARTITIONS", "6"))
REDIS_URL = os.environ.get("REDIS_URL")
FEATURE_PREFIX = os.environ.get("FEATURE_STORE_PREFIX", "rl:feat")


def db():
    return psycopg.connect(DB, row_factory=dict_row, autocommit=True, connect_timeout=5)


def percentile(values, q):
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(q / 100 * (len(ordered) - 1))))
    return round(ordered[index], 2)


def write(out: Path, name: str, data: dict):
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{name}.json").write_text(json.dumps(data, indent=2, default=str))
    print(json.dumps({"phase": name, **{k: v for k, v in data.items() if k not in ("timeline", "backlog")}},
                     default=str))


def transaction(rng: random.Random) -> dict:
    # Rules: review at >= 1000.00, block at >= 5000.00 (demo-rules-v1). Mostly small amounts.
    amount = rng.choices([rng.randint(500, 90_000), rng.randint(100_000, 400_000), rng.randint(500_000, 900_000)],
                         weights=[85, 10, 5])[0]
    return {"external_id": uuid4().hex, "account_id": f"rel-acct-{rng.randint(1, 200)}", "amount_minor": amount,
            "currency": "USD", "merchant_category": rng.choice(["retail", "travel", "digital_goods", "grocery"]),
            "occurred_at": (datetime.now(UTC) - timedelta(seconds=rng.randint(0, 3600))).isoformat()}


def backlog_sample(connection) -> dict:
    row = connection.execute(
        "SELECT (SELECT count(*) FROM outbox_events WHERE published_at IS NULL) AS unpublished, "
        "(SELECT extract(epoch FROM now() - min(created_at)) FROM outbox_events WHERE published_at IS NULL) AS oldest_s, "
        "(SELECT count(*) FROM transactions t WHERE t.decision->>'decision' IN ('review','block') AND NOT EXISTS "
        " (SELECT 1 FROM review_cases c WHERE c.transaction_id = t.id)) AS cases_behind, "
        "(SELECT count(*) FROM investigation_jobs WHERE status IN ('queued','running')) AS jobs_waiting"
    ).fetchone()
    return {k: (round(float(v), 2) if v is not None else None) for k, v in row.items()}


class Sampler(threading.Thread):
    def __init__(self, started: float):
        super().__init__(daemon=True)
        self.started, self.stop, self.samples = started, threading.Event(), []

    def run(self):
        while not self.stop.is_set():
            try:
                with db() as connection:
                    self.samples.append({"t": round(time.monotonic() - self.started, 1), **backlog_sample(connection)})
            except psycopg.Error as error:
                self.samples.append({"t": round(time.monotonic() - self.started, 1), "error": type(error).__name__})
            self.stop.wait(1)


def load(args):
    started = time.monotonic()
    deadline = started + args.seconds
    interval = args.concurrency / args.rate  # per-thread pacing keeps the total at or below --rate
    lock = threading.Lock()
    results, sent = [], []  # sent: (merchant, body) for duplicate retries
    sampler = Sampler(started)
    sampler.start()

    def one(client, merchant, body, duplicate):
        t0 = time.monotonic()
        try:
            response = client.post(f"{API}/v1/transactions", json=body, timeout=10,
                                   headers={"X-API-Key": KEYS[merchant], "Idempotency-Key": body["external_id"]})
            status, replayed = response.status_code, response.headers.get("Idempotency-Replayed") == "true"
            decision = response.json().get("decision") if status in (200, 201) else None
        except httpx.HTTPError as error:
            status, replayed, decision = type(error).__name__, False, None
        latency = (time.monotonic() - t0) * 1000
        with lock:
            results.append({"t": round(t0 - started, 2), "ms": latency, "status": status, "duplicate": duplicate,
                            "replayed": replayed, "merchant": merchant, "key": body["external_id"],
                            "decision": decision})

    def worker(index):
        local = random.Random(args.seed * 1000 + index)
        with httpx.Client() as client:
            next_at = time.monotonic()
            while time.monotonic() < deadline:
                with lock:
                    previous = local.choice(sent) if sent and local.random() < args.duplicate_rate else None
                if previous:
                    one(client, previous[0], previous[1], True)
                else:
                    merchant = local.choice(MERCHANTS)
                    body = transaction(local)
                    with lock:
                        sent.append((merchant, body))
                    one(client, merchant, body, False)
                next_at += interval
                time.sleep(max(0.0, next_at - time.monotonic()))

    with ThreadPoolExecutor(args.concurrency) as pool:
        list(pool.map(worker, range(args.concurrency)))
    elapsed = time.monotonic() - started
    sampler.stop.set()
    sampler.join(5)
    ok = [r for r in results if r["status"] in (200, 201)]
    by_status = {}
    for r in results:
        by_status[str(r["status"])] = by_status.get(str(r["status"]), 0) + 1
    errors = [r for r in results if r["status"] not in (200, 201)]
    duplicates = [r for r in results if r["duplicate"]]
    data = {
        "label": args.label, "seconds": round(elapsed, 1), "concurrency": args.concurrency, "rate_limit": args.rate,
        "requests": len(results), "throughput_rps": round(len(results) / elapsed, 1),
        "status_counts": by_status, "error_rate": round(len(errors) / max(1, len(results)), 4),
        "latency_ms_ok": {"p50": percentile([r["ms"] for r in ok], 50), "p95": percentile([r["ms"] for r in ok], 95),
                          "p99": percentile([r["ms"] for r in ok], 99), "max": percentile([r["ms"] for r in ok], 100)},
        "duplicates_sent": len(duplicates),
        "duplicates_replayed": sum(1 for r in duplicates if r["replayed"]),
        "duplicates_created_new": sum(1 for r in duplicates if r["status"] == 201),
        "error_seconds": sorted({int(r["t"]) for r in errors}),
        "backlog_peak": {k: max((s.get(k) or 0) for s in sampler.samples) for k in ("unpublished", "cases_behind")}
        if sampler.samples else {},
        "backlog": sampler.samples,
    }
    write(Path(args.out), f"load-{args.label}", data)
    # Every accepted key, for verify (a retry of an errored request is a new attempt with the same key).
    with (Path(args.out) / "submitted.jsonl").open("a") as handle:
        for merchant, body in sent:
            handle.write(json.dumps({"merchant": merchant, "key": body["external_id"]}) + "\n")
    with (Path(args.out) / "responses.jsonl").open("a") as handle:
        for r in results:
            handle.write(json.dumps({k: r[k] for k in ("merchant", "key", "status", "decision", "duplicate")}) + "\n")


def watermarks_fresh(since_ms: int) -> tuple[bool, dict]:
    if not REDIS_URL:
        return True, {}
    import redis

    try:
        raw = redis.Redis.from_url(REDIS_URL, socket_timeout=2).hgetall(f"{FEATURE_PREFIX}:watermark")
    except redis.RedisError as error:
        return False, {"error": type(error).__name__}
    values = {int(k): int(v) for k, v in raw.items()}
    return all(values.get(p, 0) >= since_ms for p in range(PARTITIONS)), values


def drain(args):
    started, since_ms = time.monotonic(), int(time.time() * 1000)
    last = {}
    while time.monotonic() - started < args.timeout:
        try:
            with db() as connection:
                last = backlog_sample(connection)
        except psycopg.Error as error:
            last = {"error": type(error).__name__}
        fresh, _marks = watermarks_fresh(since_ms)
        if last.get("unpublished") == 0 and last.get("cases_behind") == 0 and fresh:
            write(Path(args.out), f"drain-{args.label}", {"label": args.label, "drained": True,
                                                          "seconds_to_drain": round(time.monotonic() - started, 1)})
            return 0
        time.sleep(0.5)
    write(Path(args.out), f"drain-{args.label}", {"label": args.label, "drained": False, "timeout_s": args.timeout,
                                                  "last_backlog": last, "watermarks": watermarks_fresh(since_ms)[1]})
    return 1


def topic_events(topic: str, timeout: float = 20) -> list[dict]:
    consumer = Consumer({"bootstrap.servers": KAFKA, "group.id": f"reliability-{uuid4().hex}",
                         "auto.offset.reset": "earliest", "enable.auto.commit": False,
                         "isolation.level": "read_committed"})
    metadata = consumer.list_topics(topic, timeout=10).topics[topic]
    ends = {}
    for partition in metadata.partitions:
        _low, high = consumer.get_watermark_offsets(TopicPartition(topic, partition), timeout=10)
        ends[partition] = high
    consumer.assign([TopicPartition(topic, p, 0) for p in ends])
    events, deadline = [], time.monotonic() + timeout
    done = {p for p, high in ends.items() if high == 0}
    while len(done) < len(ends) and time.monotonic() < deadline:
        message = consumer.poll(0.5)
        if message is None or message.error():
            continue
        events.append(json.loads(message.value()))
        if message.offset() + 1 >= ends[message.partition()]:
            done.add(message.partition())
    consumer.close()
    return events


def analyst_session(connection, merchant: str) -> dict:
    """A real analyst session for this isolated stack (no identity provider needed for load)."""
    from app import auth
    from app.settings import Settings

    settings = Settings(database_url=DB, merchant_api_keys=KEYS, _env_file=None)
    issuer, email = "https://reliability.invalid", f"load-analyst@{merchant}.invalid"
    auth.grant(connection, issuer=issuer, email=email, merchant_id=merchant, role="analyst", actor="reliability")
    token, row = auth.create_session(connection, settings, issuer=issuer, subject=f"sub-{merchant}", email=email,
                                     name="Load analyst")
    return {"Cookie": f"{settings.session_cookie_name}={token}", "X-CSRF-Token": row["csrf_token"],
            "X-RiskLens-Merchant": merchant}


def feedback(args):
    merchant = MERCHANTS[0]
    with db() as connection:
        headers = analyst_session(connection, merchant)
        cases = connection.execute(
            "SELECT id, version FROM review_cases WHERE merchant_id=%s AND case_status='open' ORDER BY created_at "
            "LIMIT %s", (merchant, args.cases)).fetchall()
    outcomes = {"applied": 0, "conflict": 0, "other": {}}
    applied_ids = []

    def attempt(client, case, action):
        response = client.post(f"{API}/v1/cases/{case['id']}/disposition", headers=headers, timeout=10,
                               json={"action": action, "expected_version": case["version"]})
        return response.status_code

    with httpx.Client() as client, ThreadPoolExecutor(4) as pool:
        for case in cases:
            # Two identical concurrent submissions (a double click or a client retry) and a conflicting one.
            actions = ["confirm_fraud", "confirm_fraud", "false_positive"]
            statuses = list(pool.map(attempt, [client] * 3, [case] * 3, actions))
            for status in statuses:
                if status == 200:
                    outcomes["applied"] += 1
                elif status == 409:
                    outcomes["conflict"] += 1
                else:
                    outcomes["other"][str(status)] = outcomes["other"].get(str(status), 0) + 1
            if 200 in statuses:
                applied_ids.append(str(case["id"]))
    # Wait (bounded) for the publisher, then read both topics.
    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline:
        with db() as connection:
            pending = connection.execute("SELECT count(*) AS n FROM outbox_events WHERE published_at IS NULL "
                                         "AND event_type='case.disposition_changed'").fetchone()["n"]
        if pending == 0:
            break
        time.sleep(0.5)
    feedback_events = [e for e in topic_events(FEEDBACK_TOPIC) if e.get("case_id") in applied_ids]
    decided_with_feedback = [e for e in topic_events(DECIDED_TOPIC) if e.get("event_type") == "case.disposition_changed"]
    event_ids = [e["event_id"] for e in feedback_events]
    with db() as connection:
        versions = connection.execute("SELECT version FROM review_cases WHERE id = ANY(%s::uuid[])",
                                      (applied_ids,)).fetchall()
        audits = connection.execute(
            "SELECT count(*) AS n FROM audit_records WHERE event_type='case.disposition_changed' "
            "AND payload->>'case_id' = ANY(%s)", (applied_ids,)).fetchone()["n"]
    data = {
        "cases": len(cases), "attempts": 3 * len(cases), **outcomes,
        "exactly_one_applied_per_case": outcomes["applied"] == len(cases),
        "feedback_events": len(feedback_events), "distinct_feedback_event_ids": len(set(event_ids)),
        "kafka_redeliveries_in_topic": len(event_ids) - len(set(event_ids)),
        "feedback_events_on_decision_topic": len(decided_with_feedback),
        "case_versions_after": sorted({v["version"] for v in versions}),
        "audit_records": audits,
        "actor_is_individual": all((e.get("actor") or {}).get("type") == "analyst" for e in feedback_events),
    }
    data["ok"] = (data["exactly_one_applied_per_case"] and data["distinct_feedback_event_ids"] == len(cases)
                  and data["feedback_events_on_decision_topic"] == 0 and data["audit_records"] == len(cases)
                  and data["actor_is_individual"])
    write(Path(args.out), "feedback", data)
    return 0 if data["ok"] else 1


def jobs(args):
    merchant = MERCHANTS[1]
    with db() as connection:
        cases = [str(r["id"]) for r in connection.execute(
            "SELECT id FROM review_cases WHERE merchant_id=%s ORDER BY created_at LIMIT %s",
            (merchant, args.cases)).fetchall()]
    statuses = {}
    with httpx.Client() as client, ThreadPoolExecutor(4) as pool:
        def request(case_id):
            response = client.post(f"{API}/v1/cases/{case_id}/investigations", timeout=10,
                                   headers={"X-API-Key": KEYS[merchant]})
            return response.status_code, response.json().get("job_id") if response.status_code < 300 else None

        for case_id in cases:
            pair = list(pool.map(request, [case_id, case_id]))  # duplicate concurrent requests
            statuses[case_id] = pair
    started, final = time.monotonic(), []
    while time.monotonic() - started < args.timeout:
        with db() as connection:
            final = connection.execute(
                "SELECT case_id, status, status_reason, attempts, extract(epoch FROM finished_at - created_at) AS s "
                "FROM investigation_jobs WHERE case_id = ANY(%s::uuid[])", (cases,)).fetchall()
        if final and all(j["status"] in ("completed", "incomplete", "failed") for j in final):
            break
        time.sleep(0.5)
    per_case = {}
    for job in final:
        per_case[str(job["case_id"])] = per_case.get(str(job["case_id"]), 0) + 1
    data = {
        "cases": len(cases), "requests": 2 * len(cases),
        "same_job_for_duplicates": all(len({j for _s, j in pair}) == 1 for pair in statuses.values()),
        "jobs_per_case_max": max(per_case.values()) if per_case else 0,
        "statuses": {s: sum(1 for j in final if j["status"] == s) for s in {j["status"] for j in final}},
        "max_attempts": max((j["attempts"] for j in final), default=0),
        "seconds_to_all_finished": round(time.monotonic() - started, 1),
        "job_seconds_p50": percentile([float(j["s"]) for j in final if j["s"] is not None], 50),
        "job_seconds_max": percentile([float(j["s"]) for j in final if j["s"] is not None], 100),
    }
    data["ok"] = (data["same_job_for_duplicates"] and data["jobs_per_case_max"] == 1
                  and data["statuses"].get("completed", 0) == len(cases))
    write(Path(args.out), "jobs", data)
    return 0 if data["ok"] else 1


def verify(args):
    out = Path(args.out)
    submitted = [json.loads(line) for line in (out / "submitted.jsonl").read_text().splitlines()]
    responses = [json.loads(line) for line in (out / "responses.jsonl").read_text().splitlines()]
    accepted = {(r["merchant"], r["key"]) for r in responses if r["status"] in (200, 201)}
    keys = {(s["merchant"], s["key"]) for s in submitted}
    with db() as connection:
        stored = connection.execute("SELECT merchant_id, idempotency_key, count(*) AS n FROM transactions "
                                    "WHERE merchant_id = ANY(%s) GROUP BY 1, 2", (MERCHANTS,)).fetchall()
        stored_keys = {(r["merchant_id"], r["idempotency_key"]) for r in stored}
        outbox = connection.execute(
            "SELECT count(*) AS events, count(DISTINCT transaction_id) AS transactions, "
            "count(*) FILTER (WHERE published_at IS NULL) AS unpublished FROM outbox_events "
            "WHERE event_type='transaction.decided'").fetchone()
        transactions = connection.execute("SELECT count(*) AS n FROM transactions").fetchone()["n"]
        cases = connection.execute(
            "SELECT count(*) AS cases, count(DISTINCT transaction_id) AS distinct_tx FROM review_cases").fetchone()
        need_case = connection.execute("SELECT count(*) AS n FROM transactions WHERE decision->>'decision' "
                                       "IN ('review','block')").fetchone()["n"]
        processed = {r["consumer"]: r["n"] for r in connection.execute(
            "SELECT consumer, count(*) AS n FROM consumer_processed_events GROUP BY 1").fetchall()}
        dead = connection.execute("SELECT count(*) AS n FROM consumer_dead_letters").fetchone()["n"]
    decided = topic_events(DECIDED_TOPIC, timeout=30)
    ids = [e["event_id"] for e in decided]
    data = {
        "keys_submitted": len(keys), "keys_accepted": len(accepted), "transactions_stored": transactions,
        "max_rows_per_idempotency_key": max((r["n"] for r in stored), default=0),
        "accepted_but_missing": len(accepted - stored_keys),
        "stored_without_an_accepted_response": len(stored_keys - accepted),
        "outbox": dict(outbox), "cases": dict(cases), "transactions_needing_case": need_case,
        "decided_topic_messages": len(ids), "decided_topic_distinct_events": len(set(ids)),
        "decided_topic_redeliveries": len(ids) - len(set(ids)),
        "consumer_processed_events": processed, "dead_letters": dead,
    }
    data["ok"] = (data["max_rows_per_idempotency_key"] == 1 and data["accepted_but_missing"] == 0
                  and outbox["events"] == transactions == outbox["transactions"] and outbox["unpublished"] == 0
                  and cases["cases"] == cases["distinct_tx"] == need_case
                  and data["decided_topic_distinct_events"] == transactions and dead == 0)
    write(out, "verify", data)
    return 0 if data["ok"] else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("load")
    p.add_argument("--label", required=True)
    p.add_argument("--seconds", type=float, default=30)
    p.add_argument("--concurrency", type=int, default=8)
    p.add_argument("--rate", type=float, default=80, help="upper bound on requests per second (all threads)")
    p.add_argument("--duplicate-rate", type=float, default=0.1)
    p.add_argument("--seed", type=int, default=7)
    p = sub.add_parser("drain")
    p.add_argument("--label", required=True)
    p.add_argument("--timeout", type=float, default=120)
    p = sub.add_parser("feedback")
    p.add_argument("--cases", type=int, default=20)
    p.add_argument("--timeout", type=float, default=60)
    p = sub.add_parser("jobs")
    p.add_argument("--cases", type=int, default=10)
    p.add_argument("--timeout", type=float, default=120)
    sub.add_parser("verify")
    args = parser.parse_args(argv)
    if args.command == "load":
        if not (1 <= args.concurrency <= 32 and 0 < args.seconds <= 300 and 0 < args.rate <= 500):
            raise SystemExit("Limits: concurrency 1-32, seconds <= 300, rate <= 500")
        load(args)
        return 0
    return {"drain": drain, "feedback": feedback, "jobs": jobs, "verify": verify}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())

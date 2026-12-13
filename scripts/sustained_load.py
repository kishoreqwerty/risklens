"""Sustained load driver (Phase 7, spec item 3). Runs inside the disposable stack of scripts/reliability_check.sh
(MODE=sustained); never against the development stack. Synthetic traffic, fake investigation provider.

    sustained    open-loop traffic at a fixed offered rate per merchant, with a request mix (new transactions,
                 idempotent retries, reads, investigation requests); records per-request latency, status and
                 client dispatch lateness, and samples backlog, Kafka consumer lag and the investigation queue once
                 per second. The orchestrator pauses the case consumer at a known time (written to pause.json);
                 steady-state and recovery figures are computed for separate windows. Pass criteria are evaluated.
    verify-jobs  every investigation request reconciled with the stored jobs: one job per case, duplicates got the
                 same job, every job finished, nothing lost

Throughput reported here is what was observed at the offered load on the test host, not capacity.
"""

import argparse
import itertools
import json
import random
import statistics
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import httpx
import psycopg
from confluent_kafka import Consumer, TopicPartition

from scripts.reliability_load import (
    API,
    DECIDED_TOPIC,
    KAFKA,
    KEYS,
    MERCHANTS,
    PARTITIONS,
    backlog_sample,
    db,
    percentile,
    transaction,
    write,
)

GROUPS = {"case_consumer": "risklens-cases", "feature_worker": "risklens-features"}
MIX = (("txn_new", 84), ("txn_retry", 5), ("read", 10), ("job", 1))  # percent of scheduled requests
OK_STATUS = {"txn_new": {201}, "txn_retry": {200, 201}, "read": {200}, "job": {200, 202}}
EXPECTED_REFUSALS = {"job": {503}}  # 503 QUEUE_FULL is a documented refusal; anything else unexpected is an error


class KafkaLag:
    """Committed offsets of the real consumer groups versus the topic's high watermarks (no group is joined)."""

    def __init__(self):
        base = {"bootstrap.servers": KAFKA, "enable.auto.commit": False, "socket.timeout.ms": 3000}
        self.meta = Consumer({**base, "group.id": f"sustained-lag-{uuid4().hex}"})
        self.groups = {name: Consumer({**base, "group.id": group}) for name, group in GROUPS.items()}
        self.partitions = [TopicPartition(DECIDED_TOPIC, p) for p in range(PARTITIONS)]

    def sample(self) -> dict:
        highs = {tp.partition: self.meta.get_watermark_offsets(tp, timeout=2, cached=False)[1] for tp in self.partitions}
        out = {"topic_high": sum(highs.values())}
        for name, consumer in self.groups.items():
            committed = consumer.committed(self.partitions, timeout=2)
            out[f"lag_{name}"] = sum(highs[tp.partition] - max(tp.offset, 0) for tp in committed)
        return out

    def close(self):
        for consumer in (self.meta, *self.groups.values()):
            consumer.close()


class Sampler(threading.Thread):
    def __init__(self, out: Path):
        super().__init__(daemon=True)
        self.stop, self.samples, self.out = threading.Event(), [], out

    def run(self):
        lag = KafkaLag()
        try:
            while not self.stop.is_set():
                t, sample = time.time(), {}
                try:
                    with db() as connection:
                        sample.update(backlog_sample(connection))
                        row = connection.execute(
                            "SELECT (SELECT count(*) FROM consumer_processed_events WHERE consumer='case_consumer') AS "
                            "processed_case_consumer, (SELECT count(*) FROM consumer_dead_letters) AS dead_letters, "
                            "(SELECT count(*) FROM investigation_jobs WHERE status='running') AS jobs_running").fetchone()
                        sample.update(row)
                except psycopg.Error as error:
                    sample["db_error"] = type(error).__name__
                try:
                    sample.update(lag.sample())
                except Exception as error:  # noqa: BLE001 - a lag read failure is recorded, not fatal
                    sample["kafka_error"] = type(error).__name__
                self.samples.append({"t": round(t, 2), **sample})
                self.stop.wait(max(0.0, 1.0 - (time.time() - t)))
        finally:
            lag.close()


class CaseCache(threading.Thread):
    """Recent review cases per merchant, for investigation requests (refreshed every 2 s)."""

    def __init__(self):
        super().__init__(daemon=True)
        self.stop, self.lock, self.cases = threading.Event(), threading.Lock(), {m: [] for m in MERCHANTS}

    def run(self):
        while not self.stop.is_set():
            try:
                with db() as connection:
                    for merchant in MERCHANTS:
                        rows = connection.execute("SELECT id FROM review_cases WHERE merchant_id=%s ORDER BY created_at "
                                                  "DESC LIMIT 200", (merchant,)).fetchall()
                        with self.lock:
                            self.cases[merchant] = [str(r["id"]) for r in rows]
            except psycopg.Error:
                pass
            self.stop.wait(2)

    def pick(self, rng: random.Random, merchant: str, requested: set) -> tuple[str | None, bool]:
        with self.lock:
            fresh = [c for c in self.cases[merchant] if c not in requested]
            if fresh and rng.random() >= 0.2:
                return rng.choice(fresh), False
            mine = [c for c in requested if c in self.cases[merchant]]
        return (rng.choice(mine), True) if mine else (fresh[0], False) if fresh else (None, False)


def schedule(rate_per_merchant: float, seconds: float, seed: int) -> list[tuple[float, str, str]]:
    """Offered load: evenly spaced slots per merchant (phase-shifted), each with a request kind from MIX."""
    rng, kinds, weights = random.Random(seed), [k for k, _ in MIX], [w for _, w in MIX]
    slots, interval, count = [], 1.0 / rate_per_merchant, round(seconds * rate_per_merchant)
    for index, merchant in enumerate(MERCHANTS):
        phase = interval * index / len(MERCHANTS)
        # Computed from an integer slot number, so float accumulation cannot add or drop a slot.
        slots.extend((phase + n * interval, merchant, rng.choices(kinds, weights)[0]) for n in range(count))
    return sorted(slots)


def sustained(args) -> int:
    out = Path(args.out)
    total = args.warmup + args.steady + args.pause + args.recovery
    slots = schedule(args.rate_per_merchant, total, args.seed)
    start = time.time() + 2.0
    (out / "sustained-start.json").write_text(json.dumps({"start_epoch": start, "warmup": args.warmup,
                                                          "steady": args.steady, "pause": args.pause,
                                                          "recovery": args.recovery}))
    sampler, cache = Sampler(out), CaseCache()
    sampler.start()
    cache.start()
    lock, results, next_slot = threading.Lock(), [], [0]
    sent = {m: [] for m in MERCHANTS}       # merchant -> accepted keys and bodies (for retries/reads)
    requested = {m: set() for m in MERCHANTS}

    def take():
        with lock:
            if next_slot[0] >= len(slots):
                return None
            next_slot[0] += 1
            return slots[next_slot[0] - 1]

    def run(worker: int):
        rng = random.Random(args.seed * 7919 + worker)
        with httpx.Client(timeout=args.request_timeout) as client:
            while (slot := take()) is not None:
                offset, merchant, kind = slot
                due = start + offset
                time.sleep(max(0.0, due - time.time()))
                headers, key, case_id, duplicate = {"X-API-Key": KEYS[merchant]}, None, None, False
                with lock:
                    previous = list(sent[merchant][-500:])
                if kind == "txn_retry" and not previous:
                    kind = "txn_new"
                if kind == "read" and not previous:
                    kind = "txn_new"
                if kind == "job":
                    case_id, duplicate = cache.pick(rng, merchant, requested[merchant])
                    if case_id is None:
                        kind = "txn_new"
                began = time.time()
                lateness = began - due
                try:
                    if kind in ("txn_new", "txn_retry"):
                        body = transaction(rng) if kind == "txn_new" else rng.choice(previous)[1]
                        key = body["external_id"]
                        response = client.post(f"{API}/v1/transactions", json=body,
                                               headers={**headers, "Idempotency-Key": key})
                        if kind == "txn_new" and response.status_code == 201:
                            with lock:
                                sent[merchant].append((response.json()["transaction_id"], body))
                    elif kind == "read":
                        if rng.random() < 0.5:
                            response = client.get(f"{API}/v1/cases", params={"limit": 20}, headers=headers)
                        else:
                            response = client.get(f"{API}/v1/transactions/{rng.choice(previous)[0]}", headers=headers)
                    else:
                        with lock:
                            requested[merchant].add(case_id)
                        response = client.post(f"{API}/v1/cases/{case_id}/investigations", headers=headers)
                    status = response.status_code
                    detail = response.json() if kind == "job" else None
                except httpx.TimeoutException:
                    status, detail = "timeout", None
                except httpx.HTTPError as error:
                    status, detail = type(error).__name__, None
                record = {"t": round(began, 3), "lateness_ms": round(lateness * 1000, 2),
                          "ms": round((time.time() - began) * 1000, 2), "kind": kind, "merchant": merchant,
                          "status": status, "key": key, "case_id": case_id, "duplicate": duplicate}
                if kind == "job" and isinstance(detail, dict):
                    record["job_id"] = detail.get("job_id")
                    record["code"] = (detail.get("detail") or {}).get("code") if status == 503 else None
                with lock:
                    results.append(record)

    with ThreadPoolExecutor(args.concurrency) as pool:
        list(pool.map(run, range(args.concurrency)))
    traffic_end = time.time()
    # Drain (bounded): outbox empty, every review/block decision has its case, consumer lag 0, jobs finished.
    drained, drain_started = None, time.time()
    while time.time() - drain_started < args.drain_timeout:
        last = sampler.samples[-1] if sampler.samples else {}
        if (last.get("unpublished") == 0 and last.get("cases_behind") == 0 and last.get("lag_case_consumer") == 0
                and last.get("lag_feature_worker") == 0 and last.get("jobs_waiting") == 0):
            drained = round(time.time() - traffic_end, 1)
            break
        time.sleep(1)
    time.sleep(1.5)
    sampler.stop.set()
    cache.stop.set()
    sampler.join(10)
    pause_file, waited = out / "pause.json", time.time()
    while not pause_file.exists() and time.time() - waited < 30:
        time.sleep(0.5)
    pause = json.loads(pause_file.read_text()) if pause_file.exists() else None
    report = analyse(args, start, traffic_end, results, sampler.samples, pause, drained, len(slots))
    with (out / "sustained-requests.jsonl").open("w") as handle:
        for r in results:
            handle.write(json.dumps(r) + "\n")
    (out / "sustained-samples.json").write_text(json.dumps(sampler.samples))
    # Feed the existing reconciliation (verify): every new transaction key and every transaction response.
    with (out / "submitted.jsonl").open("a") as submitted, (out / "responses.jsonl").open("a") as responses:
        for r in results:
            if r["kind"] in ("txn_new", "txn_retry") and r["key"]:
                if r["kind"] == "txn_new":
                    submitted.write(json.dumps({"merchant": r["merchant"], "key": r["key"]}) + "\n")
                responses.write(json.dumps({"merchant": r["merchant"], "key": r["key"], "status": r["status"],
                                            "decision": None, "duplicate": r["kind"] == "txn_retry"}) + "\n")
    with (out / "jobs-requested.jsonl").open("w") as handle:
        for r in results:
            if r["kind"] == "job":
                handle.write(json.dumps({k: r.get(k) for k in ("merchant", "case_id", "status", "job_id", "code",
                                                                "duplicate")}) + "\n")
    write(out, "sustained", report)
    return 0 if report["passed"] else 1


def window(samples, lo, hi):
    return [s for s in samples if lo <= s["t"] < hi]


def stats(values):
    values = [v for v in values if v is not None]
    return {"max": max(values), "mean": round(statistics.mean(values), 1)} if values else None


def analyse(args, start, traffic_end, results, samples, pause, drained, offered) -> dict:
    duration = traffic_end - start
    warm_end = start + args.warmup
    pause_start = pause["pause_start"] if pause else warm_end + args.steady
    pause_end = pause["pause_end"] if pause else pause_start + args.pause
    steady = [r for r in results if warm_end <= r["t"] < pause_start]
    steady_seconds = pause_start - warm_end

    def by_kind(rows, kind):
        group = [r for r in rows if r["kind"] == kind]
        ok = [r for r in group if r["status"] in OK_STATUS[kind]]
        return {"requests": len(group), "ok": len(ok), "status_counts": dict(Counter(str(r["status"]) for r in group)),
                "latency_ms_ok": {q: percentile([r["ms"] for r in ok], n) for q, n in
                                  (("p50", 50), ("p95", 95), ("p99", 99), ("max", 100))}}

    unexpected = [r for r in results if r["status"] not in OK_STATUS[r["kind"]]
                  and r["status"] not in EXPECTED_REFUSALS.get(r["kind"], set())]
    refusals = [r for r in results if r["status"] in EXPECTED_REFUSALS.get(r["kind"], set())]
    lateness = [r["lateness_ms"] for r in results]
    for sample in samples:  # decided events the case consumer has not processed yet (it processes every one)
        if sample.get("topic_high") is not None and sample.get("processed_case_consumer") is not None:
            sample["processing_backlog"] = max(0, sample["topic_high"] - sample["processed_case_consumer"])
    steady_samples = window(samples, warm_end, pause_start)
    third = max(1, len(steady_samples) // 3)
    early, late = steady_samples[:third], steady_samples[-third:]
    keys = ("unpublished", "cases_behind", "processing_backlog", "lag_case_consumer", "lag_feature_worker",
            "jobs_waiting")
    steady_backlog = {k: stats([s.get(k) for s in steady_samples]) for k in keys}
    trend = {k: {"first_third_mean": stats([s.get(k) for s in early]), "last_third_mean": stats([s.get(k) for s in late])}
             for k in ("processing_backlog", "lag_case_consumer", "unpublished")}
    # Recovery: the case consumer paused at pause_start, resumed at pause_end, traffic continued. Two views:
    # processing (events actually handled, from the consumer's own bookkeeping) and committed lag (what Kafka
    # reports for the group; offsets are committed asynchronously, so it trails processing).
    recovery_samples = window(samples, pause_start, traffic_end + 300)
    peak = max(recovery_samples, key=lambda s: s.get("processing_backlog") or 0) if recovery_samples else {}
    before_resume = [s for s in samples if s["t"] < pause_end][-1:]
    after = [s for s in recovery_samples if s["t"] >= pause_end]

    def first(predicate):
        hit = next((s for s in after if predicate(s)), None)
        return round(hit["t"] - pause_end, 1) if hit else None

    processing_caught_up = first(lambda s: (s.get("processing_backlog") or 0) <= args.caught_up_lag
                                 and (s.get("cases_behind") or 0) <= args.caught_up_lag)
    committed_caught_up = first(lambda s: (s.get("lag_case_consumer") or 0) <= args.caught_up_lag)
    rates = []  # 1-second processing rates from the last sample before resume onwards
    series = before_resume + after
    for a, b in itertools.pairwise(series):
        if a.get("processed_case_consumer") is not None and b.get("processed_case_consumer") is not None:
            rates.append((b["processed_case_consumer"] - a["processed_case_consumer"]) / (b["t"] - a["t"]))
    steady_rates = []
    for a, b in zip(steady_samples, steady_samples[5:]):
        if a.get("processed_case_consumer") is not None and b.get("processed_case_consumer") is not None:
            steady_rates.append((b["processed_case_consumer"] - a["processed_case_consumer"]) / (b["t"] - a["t"]))
    txn_steady = by_kind(steady, "txn_new")
    report = {
        "workload": {"merchants": len(MERCHANTS), "rate_per_merchant_rps": args.rate_per_merchant,
                     "offered_rps": round(args.rate_per_merchant * len(MERCHANTS), 1), "mix_percent": dict(MIX),
                     "warmup_s": args.warmup, "steady_s": args.steady, "pause_s": args.pause,
                     "recovery_s": args.recovery, "concurrency": args.concurrency,
                     "request_timeout_s": args.request_timeout, "seed": args.seed},
        "overall": {"duration_s": round(duration, 1), "scheduled": offered, "completed": len(results),
                    "achieved_rps": round(len(results) / duration, 2), "timeouts": sum(r["status"] == "timeout" for r in results),
                    "unexpected": len(unexpected), "unexpected_by_status": dict(Counter(str(r["status"]) for r in unexpected)),
                    "expected_refusals": dict(Counter(f"{r['kind']}:{r['status']}:{r.get('code')}" for r in refusals)),
                    "dispatch_lateness_ms": {q: percentile(lateness, n) for q, n in (("p50", 50), ("p95", 95),
                                                                                    ("p99", 99), ("max", 100))}},
        "steady": {"seconds": round(steady_seconds, 1), "offered_rps": round(args.rate_per_merchant * len(MERCHANTS), 1),
                   "achieved_rps": round(len(steady) / steady_seconds, 2) if steady_seconds > 0 else None,
                   "transactions_new": txn_steady, "transactions_retry": by_kind(steady, "txn_retry"),
                   "reads": by_kind(steady, "read"), "investigation_requests": by_kind(steady, "job"),
                   "dispatch_lateness_ms": {q: percentile([r["lateness_ms"] for r in steady], n)
                                            for q, n in (("p50", 50), ("p95", 95), ("p99", 99))},
                   "backlog": steady_backlog, "trend": trend,
                   "case_consumer_rate_rps": stats([round(r, 1) for r in steady_rates])},
        "recovery": {"paused": "case consumer", "pause_start": pause_start, "pause_end": pause_end,
                     "pause_seconds": round(pause_end - pause_start, 1),
                     "peak_processing_backlog": peak.get("processing_backlog"),
                     "peak_committed_lag_case_consumer": max((s.get("lag_case_consumer") or 0) for s in recovery_samples)
                     if recovery_samples else None,
                     "peak_cases_behind": max((s.get("cases_behind") or 0) for s in recovery_samples)
                     if recovery_samples else None,
                     "peak_at_s_after_pause_start": round(peak["t"] - pause_start, 1) if peak else None,
                     "catch_up_rate_rps_max_1s": round(max(rates), 1) if rates else None,
                     "seconds_from_resume_to_processing_caught_up": processing_caught_up,
                     "seconds_from_resume_to_committed_lag_caught_up": committed_caught_up,
                     "requests_during_recovery": by_kind([r for r in results if r["t"] >= pause_start], "txn_new")},
        "drain_after_traffic_s": drained,
        "dead_letters_at_end": samples[-1].get("dead_letters") if samples else None,
        "jobs_submitted": sum(1 for r in results if r["kind"] == "job"),
    }
    lag_first = (trend["processing_backlog"]["first_third_mean"] or {}).get("mean") or 0
    lag_last = (trend["processing_backlog"]["last_third_mean"] or {}).get("mean") or 0
    offered_steady = report["steady"]["offered_rps"]
    criteria = {
        "achieved_rate_at_least_95pct_of_offered": (report["steady"]["achieved_rps"] or 0) >= 0.95 * offered_steady,
        "no_unexpected_responses_or_timeouts": report["overall"]["unexpected"] == 0 and report["overall"]["timeouts"] == 0,
        "no_rate_limited_requests": not any(r["status"] == 429 for r in results),
        "dispatch_lateness_p99_le_100ms": (report["steady"]["dispatch_lateness_ms"]["p99"] or 0) <= 100,
        "transaction_p99_le_250ms": (txn_steady["latency_ms_ok"]["p99"] or 0) <= 250,
        "steady_backlog_bounded": (steady_backlog["lag_case_consumer"] or {"max": 0})["max"] <= args.steady_lag_bound
        and (steady_backlog["unpublished"] or {"max": 0})["max"] <= args.steady_lag_bound,
        "no_upward_lag_trend": lag_last <= max(2 * lag_first, args.caught_up_lag),
        "caught_up_within_60s_of_resume": all(
            report["recovery"][k] is not None and report["recovery"][k] <= 60
            for k in ("seconds_from_resume_to_processing_caught_up", "seconds_from_resume_to_committed_lag_caught_up")),
        "drained_after_traffic": drained is not None,
        "no_dead_letters": (report["dead_letters_at_end"] or 0) == 0,
    }
    report["criteria"] = criteria
    report["passed"] = all(criteria.values())
    return report


def verify_jobs(args) -> int:
    out = Path(args.out)
    requested = [json.loads(line) for line in (out / "jobs-requested.jsonl").read_text().splitlines() if line]
    accepted = [r for r in requested if r["status"] in (200, 202)]
    cases = sorted({r["case_id"] for r in accepted})
    with db() as connection:
        jobs = connection.execute("SELECT id, case_id, status, status_reason, attempts FROM investigation_jobs "
                                  "WHERE case_id = ANY(%s::uuid[]) AND kind='investigation'", (cases,)).fetchall()
    per_case = Counter(str(j["case_id"]) for j in jobs)
    job_ids = {str(j["id"]) for j in jobs}
    ids_by_case = {}
    for r in accepted:
        ids_by_case.setdefault(r["case_id"], set()).add(r["job_id"])
    data = {
        "requests": len(requested), "accepted": len(accepted),
        "accepted_new": sum(1 for r in accepted if r["status"] == 202),
        "accepted_existing": sum(1 for r in accepted if r["status"] == 200),
        "refused": dict(Counter(f"{r['status']}:{r.get('code')}" for r in requested if r["status"] not in (200, 202))),
        "cases": len(cases), "jobs": len(jobs), "max_jobs_per_case": max(per_case.values(), default=0),
        "accepted_job_ids_missing": len({r["job_id"] for r in accepted} - job_ids),
        "cases_with_more_than_one_returned_job_id": sum(1 for ids in ids_by_case.values() if len(ids) > 1),
        "statuses": dict(Counter(j["status"] for j in jobs)), "max_attempts": max((j["attempts"] for j in jobs), default=0),
    }
    data["ok"] = (data["jobs"] == data["cases"] and data["max_jobs_per_case"] <= 1 and data["accepted_job_ids_missing"] == 0
                  and data["cases_with_more_than_one_returned_job_id"] == 0
                  and data["statuses"].get("completed", 0) == data["jobs"])
    write(out, "verify-jobs", data)
    return 0 if data["ok"] else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("sustained")
    p.add_argument("--rate-per-merchant", type=float, default=12)
    p.add_argument("--warmup", type=float, default=15)
    p.add_argument("--steady", type=float, default=60)
    p.add_argument("--pause", type=float, default=15)
    p.add_argument("--recovery", type=float, default=45)
    p.add_argument("--concurrency", type=int, default=32)
    p.add_argument("--request-timeout", type=float, default=10)
    p.add_argument("--drain-timeout", type=float, default=180)
    p.add_argument("--steady-lag-bound", type=int, default=250, help="max steady-state lag/backlog in events")
    p.add_argument("--caught-up-lag", type=int, default=25, help="lag at or below this counts as caught up")
    p.add_argument("--seed", type=int, default=11)
    sub.add_parser("verify-jobs")
    args = parser.parse_args(argv)
    if args.command == "sustained":
        if not (0 < args.rate_per_merchant <= 50 and 1 <= args.concurrency <= 64 and args.steady <= 7200):
            raise SystemExit("Limits: rate per merchant <= 50, concurrency 1-64, steady <= 7200 s")
        return sustained(args)
    return verify_jobs(args)


if __name__ == "__main__":
    raise SystemExit(main())

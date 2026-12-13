"""Sustained load driver (scripts/sustained_load.py): offered-load schedule and pass/fail evaluation on synthetic
records. No stack needed; the driver's module-level settings are supplied through the environment."""

import importlib
import itertools
import json
import sys
from types import SimpleNamespace

import pytest


@pytest.fixture
def driver(monkeypatch):
    monkeypatch.setenv("RELIABILITY_API_URL", "http://unused")
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused/unused")
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "unused:9092")
    monkeypatch.setenv("MERCHANT_API_KEYS", json.dumps({f"rel-{c}": f"key-{c}-0123456789abcdefghij" for c in "abcd"}))
    for name in ("scripts.sustained_load", "scripts.reliability_load"):
        sys.modules.pop(name, None)
    return importlib.import_module("scripts.sustained_load")


def args(**overrides):
    return SimpleNamespace(**{"rate_per_merchant": 12, "warmup": 10, "steady": 60, "pause": 10, "recovery": 30,
                              "concurrency": 32, "request_timeout": 10, "seed": 11, "steady_lag_bound": 250,
                              "caught_up_lag": 25, **overrides})


def test_schedule_offers_the_rate_per_merchant_with_the_request_mix(driver):
    slots = driver.schedule(12, 100, seed=3)
    per_merchant = {m: sum(1 for _, merchant, _ in slots if merchant == m) for m in driver.MERCHANTS}
    assert set(per_merchant.values()) == {1200} and len(per_merchant) == 4  # 12/s x 100 s each
    assert all(a[0] <= b[0] for a, b in itertools.pairwise(slots))  # time-ordered
    kinds = {k: sum(1 for *_, kind in slots if kind == k) / len(slots) for k, _ in driver.MIX}
    assert abs(kinds["txn_new"] - 0.84) < 0.03 and abs(kinds["read"] - 0.10) < 0.02 and kinds["job"] < 0.03
    # A merchant at 12/s is 720 per 60 s, below the API's default limit of 1,200 per 60 s.
    assert 12 * 60 < 1200


def synthetic(driver, start, *, slow_ms=10.0, status=201, lag_steady=5, catch_up=True, extra=None):
    a = args()
    results, samples = [], []
    t = start
    while t < start + a.warmup + a.steady + a.pause + a.recovery:
        results.append({"t": t, "lateness_ms": 1.0, "ms": slow_ms, "kind": "txn_new", "merchant": "rel-a",
                        "status": status, "key": f"k{t}", "case_id": None, "duplicate": False})
        t += 1 / 48
    pause_start, pause_end = start + a.warmup + a.steady, start + a.warmup + a.steady + a.pause
    processed = 0
    for s in range(int(a.warmup + a.steady + a.pause + a.recovery) + 5):
        now = start + s
        paused = pause_start <= now < pause_end
        lag = (now - pause_start) * 6 if paused else (lag_steady if now < pause_start or catch_up else 400)
        if pause_end <= now < pause_end + 5 and catch_up:
            lag = 60 - (now - pause_end) * 12
        processed += 0 if paused else 6
        samples.append({"t": now, "unpublished": 3, "cases_behind": 0 if not paused else lag, "jobs_waiting": 0,
                        "lag_case_consumer": max(0, lag), "lag_feature_worker": 2, "processed_case_consumer": processed,
                        "topic_high": processed + max(0, int(lag)), "dead_letters": 0})
    results.extend(extra or [])
    end = start + a.warmup + a.steady + a.pause + a.recovery
    return a, results, samples, {"pause_start": pause_start, "pause_end": pause_end}, end


def test_a_healthy_run_passes_every_criterion(driver):
    a, results, samples, pause, end = synthetic(driver, 1_000.0)
    report = driver.analyse(a, 1_000.0, end, results, samples, pause, drained=3.0, offered=len(results))
    assert report["passed"], report["criteria"]
    assert report["steady"]["achieved_rps"] == pytest.approx(48, abs=0.5)
    recovery = report["recovery"]
    assert recovery["peak_processing_backlog"] >= 54 and recovery["peak_committed_lag_case_consumer"] >= 54
    assert recovery["seconds_from_resume_to_processing_caught_up"] <= 5
    assert recovery["seconds_from_resume_to_committed_lag_caught_up"] <= 5


@pytest.mark.parametrize("change, failed", [
    ({"slow_ms": 400.0}, "transaction_p99_le_250ms"),
    ({"status": 429}, "no_rate_limited_requests"),
    ({"catch_up": False}, "caught_up_within_60s_of_resume"),
    ({"lag_steady": 900}, "steady_backlog_bounded"),
])
def test_each_failure_is_reported_by_its_criterion(driver, change, failed):
    a, results, samples, pause, end = synthetic(driver, 1_000.0, **change)
    report = driver.analyse(a, 1_000.0, end, results, samples, pause, drained=None if failed.startswith("caught")
                            else 3.0, offered=len(results))
    assert not report["passed"] and report["criteria"][failed] is False


def test_queue_full_is_an_expected_refusal_and_other_errors_are_unexpected(driver):
    refusal = {"t": 1_030.0, "lateness_ms": 1.0, "ms": 5.0, "kind": "job", "merchant": "rel-a", "status": 503,
               "key": None, "case_id": "c", "duplicate": False, "code": "QUEUE_FULL"}
    error = {**refusal, "kind": "read", "status": 500, "code": None}
    a, results, samples, pause, end = synthetic(driver, 1_000.0, extra=[refusal])
    report = driver.analyse(a, 1_000.0, end, results, samples, pause, drained=3.0, offered=len(results))
    assert report["overall"]["expected_refusals"] == {"job:503:QUEUE_FULL": 1} and report["passed"]
    a, results, samples, pause, end = synthetic(driver, 1_000.0, extra=[error])
    report = driver.analyse(a, 1_000.0, end, results, samples, pause, drained=3.0, offered=len(results))
    assert report["overall"]["unexpected_by_status"] == {"500": 1} and not report["passed"]

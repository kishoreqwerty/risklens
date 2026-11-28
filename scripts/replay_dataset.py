"""Replay synthetic dataset rows through the transaction API (development check only).

The rows come from the synthetic Sparkov dataset (docs/DATA_CARD.md). They are not real
customer transactions. scripts/simulate.py remains the rule-demo simulator.

What is preserved: dataset categories, amounts (minor units), timestamps, and the
card-to-account relationship. IDs are prefixed with the run ID, so each run has its own
accounts and history and never sees another run's rows. Fraud labels are never sent;
they are written only to a local labels.csv for later offline analysis.

Order: all selected rows are submitted one at a time in (occurred_at, event_id) order.
Each request starts after the previous response, so every earlier-second row of the same
account is committed before a row is scored. Same-second rows are excluded by the
feature contract. To give the scoring window complete 30-day history, the rows from the
history period before the window are replayed first (phase "history").

Run inside the trainer container (it mounts data/ and artifacts/ and reaches the API at
http://api:8000):

    docker compose --profile ml run --rm --no-deps trainer python -m scripts.replay_dataset --label model
"""

import argparse
import json
import os
import platform
import re
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx
import numpy as np
import pandas as pd
import psycopg
from psycopg.rows import dict_row

from app.features import NUMERIC_FEATURES
from app.rules import Rules
from app.schemas import TransactionInput
from ml.dataset import load_dataset, load_spec
from ml.features import build_features

QUANTILES = [0.0, 0.5, 0.9, 0.99, 1.0]


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--label", required=True, help="short run label, e.g. rules-only or model")
    parser.add_argument("--accounts", type=int, default=int(os.getenv("REPLAY_ACCOUNTS", "40")))
    parser.add_argument("--start", default=os.getenv("REPLAY_START", "2020-07-01T00:00:00Z"))
    parser.add_argument("--days", type=float, default=float(os.getenv("REPLAY_DAYS", "7")))
    parser.add_argument("--history-days", type=float, default=30.0)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--base-url", default=os.getenv("REPLAY_API_BASE_URL", "http://api:8000"))
    parser.add_argument("--merchant", default=os.getenv("REPLAY_MERCHANT", "dataset-replay-dev"))
    parser.add_argument("--config", type=Path, default=Path("config/training.json"))
    parser.add_argument("--rules", type=Path, default=Path("config/rules.json"))
    parser.add_argument("--output-root", type=Path, default=Path("artifacts/replays"))
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z0-9-]{1,16}", args.label):
        parser.error("--label must be 1-16 characters of a-z, 0-9 or -")
    if args.accounts <= 0 or args.days <= 0 or args.history_days < 30:
        parser.error("--accounts and --days must be positive; --history-days must be at least 30")
    return args


def select_rows(frame, args):
    start = pd.Timestamp(args.start)
    end = start + pd.Timedelta(days=args.days)
    history_start = start - pd.Timedelta(days=args.history_days)
    in_window = (frame["occurred_at"] >= start) & (frame["occurred_at"] < end)
    candidates = np.array(sorted(frame.loc[in_window, "account_id"].unique()))
    if len(candidates) == 0:
        raise SystemExit("No dataset rows in the requested window")
    rng = np.random.default_rng(args.seed)
    accounts = sorted(rng.choice(candidates, size=min(args.accounts, len(candidates)), replace=False))
    chosen = frame["account_id"].isin(accounts) & (frame["occurred_at"] >= history_start) & (
        frame["occurred_at"] < end
    )
    rows = frame[chosen].sort_values(["occurred_at", "event_id"], kind="mergesort")
    phase = np.where(rows["occurred_at"] >= start, "window", "history")
    return rows.assign(phase=phase), {"start": str(start), "end": str(end), "history_start": str(history_start),
                                      "accounts": len(accounts)}


def distribution(values):
    values = np.array([value for value in values if value is not None], dtype=float)
    if len(values) == 0:
        return {"n": 0}
    return {"n": len(values), "mean": float(values.mean()),
            **{f"q{int(q * 100)}": float(np.quantile(values, q)) for q in QUANTILES}}


def latency(values_ms):
    values = np.array(values_ms, dtype=float)
    if len(values) == 0:
        return {"n": 0}
    return {"n": len(values), "p50_ms": float(np.percentile(values, 50)),
            "p95_ms": float(np.percentile(values, 95)), "p99_ms": float(np.percentile(values, 99)),
            "mean_ms": float(values.mean()), "max_ms": float(values.max())}


def parity(observed: dict, expected: pd.DataFrame, event_ids) -> dict:
    worst = {name: 0.0 for name in NUMERIC_FEATURES}
    matched = mismatched = 0
    for event_id in event_ids:
        features = observed.get(event_id)
        if features is None or event_id not in expected.index:
            continue
        matched += 1
        differences = [abs(features[name] - expected.at[event_id, name]) for name in NUMERIC_FEATURES]
        mismatched += max(differences) > 1e-9
        for name, difference in zip(NUMERIC_FEATURES, differences, strict=True):
            worst[name] = max(worst[name], difference)
    return {"rows_matched": matched, "rows_with_difference_over_1e-9": int(mismatched),
            "max_abs_difference": worst}


def main():
    args = parse_args()
    keys = json.loads(os.environ.get("DEV_MERCHANT_API_KEYS", "{}"))
    if args.merchant not in keys:
        raise SystemExit(f"No key for {args.merchant}. Run python3 scripts/setup_replay.py and recreate the API.")
    config = json.loads(args.config.read_text())
    frame = load_dataset(load_spec(Path(config["dataset_spec"])), Path(config["raw_dir"]))
    rows, window = select_rows(frame, args)
    run_id = f"replay-{args.label}-{datetime.now(UTC):%Y%m%dT%H%M%S}-{uuid4().hex[:6]}"
    output = args.output_root / run_id
    output.mkdir(parents=True)

    def scoped(value):
        return f"{run_id}.{value}"

    rules = Rules.load(args.rules)
    records = []
    with httpx.Client(base_url=args.base_url, headers={"X-API-Key": keys[args.merchant]}, timeout=30) as client:
        client.get("/health/ready").raise_for_status()
        for row in rows.itertuples(index=False):
            payload = {  # contract fields only; the label is never sent
                "external_id": scoped(row.event_id),
                "account_id": scoped(row.account_id),
                "amount_minor": int(row.amount_minor),
                "currency": row.currency,
                "merchant_category": row.merchant_category,
                "occurred_at": row.occurred_at.isoformat(),
            }
            started = time.perf_counter()
            try:
                response = client.post("/v1/transactions", json=payload,
                                       headers={"Idempotency-Key": payload["external_id"]})
                status, body = response.status_code, response.json()
            except (httpx.HTTPError, ValueError) as error:
                status, body = None, {"error": type(error).__name__}
            elapsed_ms = (time.perf_counter() - started) * 1000
            rule_action, _ = rules.evaluate(TransactionInput(**payload))
            records.append({"event_id": row.event_id, "phase": row.phase, "status_code": status,
                            "latency_ms": elapsed_ms, "rule_decision": rule_action, "response": body})

    pd.DataFrame({"external_id": [scoped(e) for e in rows["event_id"]], "label": rows["label"].to_numpy()}).to_csv(
        output / "labels.csv", index=False)
    with (output / "requests.jsonl").open("w") as file:
        for record in records:
            file.write(json.dumps(record) + "\n")

    ok = [r for r in records if r["status_code"] == 201]
    with psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row) as connection:
        events = connection.execute(
            "SELECT payload->'transaction'->>'external_id' AS external_id, schema_version, "
            "payload->'model_features' AS features FROM outbox_events WHERE merchant_id=%s "
            "AND transaction_id = ANY(%s::uuid[])",
            (args.merchant, [r["response"]["transaction_id"] for r in ok]),
        ).fetchall()
    observed = {e["external_id"].removeprefix(run_id + "."): e["features"] for e in events if e["features"]}

    replayed = rows.set_index("event_id", drop=False)
    replay_offline = build_features(replayed.reset_index(drop=True)).set_index(replayed.index)
    full_offline = build_features(frame).set_index(frame["event_id"])

    manifest_threshold = None
    summary = {"run_id": run_id, "merchant": args.merchant, "label": args.label,
               "selection": {**window, "seed": args.seed, "rows": len(rows),
                             "phases": dict(Counter(rows["phase"]))},
               "client": {"base_url": args.base_url, "concurrency": 1, "python": platform.python_version(),
                          "cpu_count": os.cpu_count()},
               "event_schema_versions": dict(Counter(e["schema_version"] for e in events)),
               "phases": {}}
    for phase in ("history", "window"):
        subset = [r for r in records if r["phase"] == phase]
        good = [r for r in subset if r["status_code"] == 201]
        assessments = [r["response"].get("model_assessment") or {} for r in good]
        statuses = Counter(f"{a.get('status')}:{a.get('fallback_reason') or '-'}" for a in assessments)
        versions = Counter(a.get("model_version") for a in assessments)
        decisions = Counter()
        for record in good:
            final = record["response"]["decision"]
            reasons = record["response"]["reason_codes"]
            if final == record["rule_decision"]:
                decisions[f"rule_{final}"] += 1
            elif record["rule_decision"] == "allow" and final == "review" and reasons == ["MODEL_FRAUD_SCORE_REVIEW"]:
                decisions["model_escalated_allow_to_review"] += 1
            else:
                decisions[f"unexpected_{record['rule_decision']}_to_{final}"] += 1
        probabilities = [a.get("fraud_probability") for a in assessments if a.get("status") == "scored"]
        anomalies = [a.get("anomaly_score") for a in assessments if a.get("status") == "scored"]
        thresholds = {a.get("fraud_review_threshold") for a in assessments if a.get("status") == "scored"}
        version = next((v for v in versions if v), None)
        if version and manifest_threshold is None:
            manifest = json.loads((Path("artifacts/models") / version / "manifest.json").read_text())
            manifest_threshold = manifest["thresholds"]["anomaly_review"]
        event_ids = [r["event_id"] for r in good]
        summary["phases"][phase] = {
            "requests": len(subset),
            "errors": len(subset) - len(good),
            "error_rate": (len(subset) - len(good)) / len(subset) if subset else 0.0,
            "status_codes": dict(Counter(str(r["status_code"]) for r in subset)),
            "assessment_status": dict(statuses),
            "model_versions": {str(k): v for k, v in versions.items()},
            "decisions": dict(decisions),
            "fraud_review_thresholds": sorted(t for t in thresholds if t is not None),
            "fraud_probability": distribution(probabilities),
            "fraud_probability_at_or_above_threshold": sum(
                p >= t for p in probabilities for t in thresholds if t is not None),
            "anomaly_score_shadow": distribution(anomalies),
            "anomaly_manifest_threshold": manifest_threshold,
            "anomaly_would_flag_if_enabled": sum(a is not None and manifest_threshold is not None
                                                 and a >= manifest_threshold for a in anomalies),
            "latency_all_requests": latency([r["latency_ms"] for r in subset]),
            "parity_vs_offline_on_replayed_rows": parity(observed, replay_offline, event_ids),
            "parity_vs_offline_full_dataset": parity(observed, full_offline, event_ids),
        }
    (output / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True))
    print(json.dumps(summary, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()

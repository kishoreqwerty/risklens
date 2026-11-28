"""Replay deterministic synthetic scenarios through the public API."""

import json
import os
from collections import Counter
from datetime import UTC, datetime
from uuid import uuid4

import httpx
from dotenv import load_dotenv

load_dotenv()
base = os.getenv("API_BASE_URL", "http://127.0.0.1:8000")
merchant = os.environ["SIMULATOR_MERCHANT"]
keys = json.loads(os.environ["MERCHANT_API_KEYS"])
count = int(os.getenv("SIMULATOR_COUNT", "30"))
accounts = int(os.getenv("SIMULATOR_ACCOUNT_COUNT", "20"))
if count <= 0 or accounts <= 0:
    raise SystemExit("Counts must be positive")
with open(os.getenv("RULES_PATH", "config/rules.json")) as file:
    rules = json.load(file)
currency, limits = next(iter(rules["currencies"].items()))
amounts = [
    max(1, limits["review_amount_minor"] // 10),
    limits["review_amount_minor"],
    limits["block_amount_minor"],
]
run_id = uuid4().hex
results = Counter()
with httpx.Client(base_url=base, headers={"X-API-Key": keys[merchant]}, timeout=15) as client:
    for index in range(count):
        external_id = f"{run_id}-{index}"
        payload = {
            "external_id": external_id,
            "account_id": f"account-{index % accounts}",
            "amount_minor": amounts[index % len(amounts)],
            "currency": currency,
            "merchant_category": "demo_retail",
            "occurred_at": datetime.now(UTC).isoformat(),
        }
        response = client.post("/v1/transactions", json=payload, headers={"Idempotency-Key": external_id})
        response.raise_for_status()
        results[response.json()["decision"]] += 1
print(json.dumps({"run_id": run_id, "submitted": count, "decisions": results}, indent=2))

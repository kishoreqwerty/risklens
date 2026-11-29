"""Post a small set of synthetic transactions for one merchant (dashboard demos and e2e tests).

    DEMO_API_KEY=... python -m scripts.seed_dashboard_demo --base-url http://127.0.0.1:8000 --prefix demo
    docker compose exec api python -m scripts.seed_dashboard_demo --merchant demo-merchant-a --prefix demo

With --merchant (and no DEMO_API_KEY), the key is looked up in the MERCHANT_API_KEYS JSON of the
environment, which the API container already has, so no key is typed or pasted.

Creates, per account, a few prior small purchases and then one transaction at the review
threshold, one at the block threshold and one allowed purchase. All data is synthetic; the
API key is read from the environment and never printed. Cases appear once the case consumer
(or `python -m streaming.cases --reconcile`) has processed the decisions.
"""

import argparse
import json
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--prefix", default="demo")
    parser.add_argument("--accounts", type=int, default=3)
    parser.add_argument("--merchant", help="look up this merchant's key in MERCHANT_API_KEYS")
    args = parser.parse_args()
    key = os.environ.get("DEMO_API_KEY")
    if not key:
        if not args.merchant:
            parser.error("set DEMO_API_KEY or pass --merchant")
        keys = json.loads(os.environ.get("MERCHANT_API_KEYS", "{}"))
        if args.merchant not in keys:
            parser.error(f"merchant {args.merchant!r} is not in MERCHANT_API_KEYS")
        key = keys[args.merchant]
    now = datetime.now(UTC).replace(microsecond=0)
    created = {"allow": 0, "review": 0, "block": 0}
    with httpx.Client(base_url=args.base_url, headers={"X-API-Key": key}, timeout=15) as client:
        for account in range(args.accounts):
            plan = [(2500 + i, "retail", now - timedelta(hours=6 - i)) for i in range(3)]
            plan += [(100000, "travel", now - timedelta(minutes=30)), (500000, "shopping_net", now - timedelta(minutes=20)),
                     (4500, "grocery_pos", now - timedelta(minutes=10))]
            for amount, category, moment in plan:
                body = {"external_id": f"{args.prefix}-{uuid4().hex}", "account_id": f"{args.prefix}-acct-{account}",
                        "amount_minor": amount, "currency": "USD", "merchant_category": category,
                        "occurred_at": moment.isoformat()}
                response = client.post("/v1/transactions", json=body, headers={"Idempotency-Key": body["external_id"]})
                response.raise_for_status()
                created[response.json()["decision"]] += 1
    print(json.dumps({"submitted": sum(created.values()), "decisions": created}))


if __name__ == "__main__":
    main()

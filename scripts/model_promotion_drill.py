"""Model promotion drill driver (Phase 7). Run by scripts/model_promotion_drill.sh.

    python -m scripts.model_promotion_drill make-bundles --out artifacts/promotion-drill/<id> --tag <id>
    python -m scripts.model_promotion_drill submit --label A        # inside the drill API container
    python -m scripts.model_promotion_drill reread <transaction-id> ...

make-bundles writes two small, valid, distinguishable bundles (the deterministic test-bundle recipe from
tests/conftest.py with different seeds and versions) and two invalid candidates derived from bundle B: one with a
tampered artifact (checksum mismatch) and one declaring another feature schema (incompatible). They are disposable
drill artifacts, not fraud models. submit/reread talk to the API on 127.0.0.1:8000 with the first configured
merchant key; keys are never printed.
"""

import argparse
import importlib.util
import json
import shutil
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

API = "http://127.0.0.1:8000"


def make_bundles(out: Path, tag: str) -> dict:
    spec = importlib.util.spec_from_file_location("drill_conftest", Path("tests/conftest.py"))
    conftest = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(conftest)
    out.mkdir(parents=True, exist_ok=False)
    versions = {"a": f"drill-model-a-{tag}", "b": f"drill-model-b-{tag}"}
    conftest.make_bundle(out / "bundle-a", versions["a"], seed=11)
    conftest.make_bundle(out / "bundle-b", versions["b"], seed=22)
    shutil.copytree(out / "bundle-b", out / "invalid-checksum")
    with open(out / "invalid-checksum" / "xgboost.json", "ab") as handle:
        handle.write(b" ")  # one extra byte: the manifest checksum no longer matches
    shutil.copytree(out / "bundle-b", out / "invalid-schema")
    manifest = json.loads((out / "invalid-schema" / "manifest.json").read_text())
    manifest["feature_schema_version"] = "txn-features-v0"
    manifest["model_version"] = f"drill-model-incompatible-{tag}"
    (out / "invalid-schema" / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True))
    print(json.dumps(versions))
    return versions


def key() -> tuple[str, str]:
    from app.settings import Settings

    merchants = Settings().merchant_api_keys
    merchant = min(merchants)
    return merchant, merchants[merchant]


def call(method: str, path: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(API + path, data=data, method=method,
                                     headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"null")


def submit(label: str) -> int:
    merchant, api_key = key()
    body = {"external_id": f"promo-{label}-{uuid4().hex[:10]}", "account_id": f"promo-acct-{uuid4().hex[:8]}",
            "amount_minor": 75_000, "currency": "USD", "merchant_category": "travel",
            "occurred_at": datetime.now(UTC).isoformat()}
    status, decision = call("POST", "/v1/transactions", body, {"X-API-Key": api_key, "Idempotency-Key": uuid4().hex})
    print(json.dumps({"label": label, "merchant": merchant, "http_status": status, "decision": decision}))
    return 0 if status == 201 else 1


def reread(ids: list[str]) -> int:
    _, api_key = key()
    rows = []
    for transaction_id in ids:
        status, decision = call("GET", f"/v1/transactions/{transaction_id}", headers={"X-API-Key": api_key})
        rows.append({"transaction_id": transaction_id, "http_status": status, "decision": decision})
    print(json.dumps(rows))
    return 0 if all(r["http_status"] == 200 for r in rows) else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    m = sub.add_parser("make-bundles")
    m.add_argument("--out", required=True)
    m.add_argument("--tag", required=True)
    s = sub.add_parser("submit")
    s.add_argument("--label", required=True)
    r = sub.add_parser("reread")
    r.add_argument("ids", nargs="+")
    args = parser.parse_args(argv)
    if args.command == "make-bundles":
        make_bundles(Path(args.out), args.tag)
        return 0
    if args.command == "submit":
        return submit(args.label)
    return reread(args.ids)


if __name__ == "__main__":
    sys.exit(main())

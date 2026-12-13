"""Model promotion helper (Phase 7). Used by scripts/model_promote.sh; see docs/OPERATIONS.md, "Model promotion and rollback".

    python -m scripts.model_promote validate <bundle-dir>          # in the API image: the API's own startup checks
    python3 scripts/model_promote.py status --api URL               # which model the running API serves
    python3 scripts/model_promote.py verify --api URL --expect V    # exit 1 unless the API serves V ("rules-only" = none)
    python3 scripts/model_promote.py record --log FILE --action promote --from-path P --to-path Q --to-version V
    python3 scripts/model_promote.py previous --log FILE            # path to roll back to (empty = rules-only)
    python3 scripts/model_promote.py verify-candidate --api URL --expect V   # candidate V loaded ("none" = off)
    python -m scripts.model_promote shadow-report [--since ISO] [--merchant M]  # in the API image (database access)

`validate` builds the API's ModelService exactly as startup does, with MODEL_REQUIRED=true, so a candidate that
passes would load, and one that fails would have made the API fall back to rule-only decisions (or refuse to
start). It checks artifact checksums, the feature contract, model shapes, a probe score and the review
thresholds. It prints one JSON object; on failure the reason is on stderr and the exit code is 1.
status/verify/record/previous use only the standard library, so they also run on the host.
"""

import argparse
import getpass
import json
import sys
import urllib.request
from datetime import UTC, datetime
from pathlib import Path


def validate(path: str) -> int:
    from app.scoring import ModelService
    from app.settings import Settings

    settings = Settings().model_copy(update={"model_bundle_path": Path(path), "model_required": True})
    try:
        service = ModelService.from_settings(settings)
    except Exception as error:  # noqa: BLE001 - every validation failure is reported, never swallowed
        print(f"INVALID candidate {path}: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    print(json.dumps({"valid": True, "path": path, **service.describe()}))
    return 0


def serving(api: str) -> dict:
    with urllib.request.urlopen(f"{api.rstrip('/')}/health/model", timeout=10) as response:
        return json.loads(response.read())


def verify(api: str, expect: str) -> int:
    try:
        model = serving(api)
    except OSError as error:
        print(f"API not reachable at {api}: {error}", file=sys.stderr)
        return 1
    actual = model["model_version"] if model["status"] == "loaded" else "rules-only"
    if expect == "rules-only" and model.get("reason") != "MODEL_NOT_CONFIGURED":
        actual = f"rules-only? ({model.get('reason')})"
    if actual != expect:
        print(f"MISMATCH: API serves {actual}, expected {expect}: {json.dumps(model)}", file=sys.stderr)
        return 1
    print(json.dumps({"verified": True, **model}))
    return 0


def verify_candidate(api: str, expect: str) -> int:
    try:
        model = serving(api)
    except OSError as error:
        print(f"API not reachable at {api}: {error}", file=sys.stderr)
        return 1
    candidate = model.get("candidate")
    actual = "none" if candidate is None else (candidate["model_version"] if candidate["status"] == "loaded"
                                               else f"unavailable ({candidate.get('error')})")
    if actual != expect:
        print(f"MISMATCH: candidate is {actual}, expected {expect}", file=sys.stderr)
        return 1
    print(json.dumps({"verified": True, "serving": model.get("model_version"), "candidate": candidate}))
    return 0


def shadow_report(since: str | None, merchant: str | None) -> int:
    """Paired serving/candidate scores from transactions.candidate_assessment, with disagreement and failure counts.
    `same_features` compares the candidate's features fingerprint with the outbox event's model_features."""
    import statistics

    import psycopg
    from psycopg.rows import dict_row

    from app.scoring import features_sha256
    from app.settings import Settings

    where, params = ["t.candidate_assessment IS NOT NULL"], []
    if since:
        where.append("t.created_at >= %s")
        params.append(since)
    if merchant:
        where.append("t.merchant_id = %s")
        params.append(merchant)
    with psycopg.connect(Settings().database_url, row_factory=dict_row) as connection:
        rows = connection.execute(
            "SELECT t.id, t.merchant_id, t.created_at, t.decision, t.candidate_assessment AS c, "
            "o.payload->'model_features' AS features FROM transactions t "
            "LEFT JOIN outbox_events o ON o.transaction_id = t.id AND o.event_type = 'transaction.decided' "
            f"WHERE {' AND '.join(where)} ORDER BY t.created_at", params).fetchall()
    pairs, statuses = [], {}
    for row in rows:
        c, served = row["c"], row["decision"].get("model_assessment") or {}
        statuses[c.get("status")] = statuses.get(c.get("status"), 0) + 1
        pair = {"transaction_id": str(row["id"]), "decision": row["decision"]["decision"],
                "serving_version": served.get("model_version"), "serving_probability": served.get("fraud_probability"),
                "serving_threshold": served.get("fraud_review_threshold"),
                "candidate_version": c.get("model_version"), "candidate_status": c.get("status"),
                "candidate_probability": c.get("fraud_probability"), "candidate_threshold": c.get("fraud_review_threshold"),
                "would_decide": c.get("would_decide"), "agrees": c.get("agrees"), "reason": c.get("reason"),
                "latency_ms": c.get("latency_ms"),
                "same_features": (c.get("features_sha256") == features_sha256(row["features"])
                                  if row["features"] is not None and c.get("features_sha256") else None)}
        pairs.append(pair)
    scored = [p for p in pairs if p["candidate_status"] == "scored"]
    latencies = [p["latency_ms"] for p in scored if p["latency_ms"] is not None]
    report = {"transactions": len(pairs), "candidate_status": statuses,
              "decision_disagreements": sum(1 for p in scored if p["agrees"] is False),
              "same_features": sum(1 for p in scored if p["same_features"] is True),
              "different_features": sum(1 for p in scored if p["same_features"] is False),
              "candidate_latency_ms": ({"median": statistics.median(latencies), "max": max(latencies),
                                        "n": len(latencies)} if latencies else None),
              "pairs": pairs}
    print(json.dumps(report, indent=2, default=str))
    return 0


def record(log: str, action: str, from_path: str, to_path: str, to_version: str, from_version: str) -> int:
    entry = {"at": datetime.now(UTC).isoformat(), "action": action, "operator": getpass.getuser(),
             "from_path": from_path, "from_version": from_version, "to_path": to_path, "to_version": to_version}
    Path(log).parent.mkdir(parents=True, exist_ok=True)
    with open(log, "a") as handle:  # append-only history; the last promote is what rollback reverses
        handle.write(json.dumps(entry) + "\n")
    print(json.dumps(entry))
    return 0


def previous(log: str) -> int:
    """The bundle that was serving before the most recent promotion still in effect (rollbacks are undone in turn)."""
    try:
        entries = [json.loads(line) for line in Path(log).read_text().splitlines() if line.strip()]
    except FileNotFoundError:
        print(f"No promotion history in {log}; nothing to roll back to", file=sys.stderr)
        return 1
    stack = []
    for entry in entries:
        if entry["action"] == "promote":
            stack.append(entry)
        elif entry["action"] == "rollback" and stack:
            stack.pop()
    if not stack:
        print(f"No promotion in effect in {log}; nothing to roll back to", file=sys.stderr)
        return 1
    print(json.dumps({"path": stack[-1]["from_path"], "version": stack[-1]["from_version"],
                      "undoes": stack[-1]["to_version"]}))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    v = sub.add_parser("validate")
    v.add_argument("path")
    for name in ("status", "verify"):
        p = sub.add_parser(name)
        p.add_argument("--api", required=True)
        if name == "verify":
            p.add_argument("--expect", required=True, help="model version, or rules-only")
    r = sub.add_parser("record")
    r.add_argument("--log", required=True)
    r.add_argument("--action", choices=["promote", "rollback"], required=True)
    r.add_argument("--from-path", default="")
    r.add_argument("--from-version", default="rules-only")
    r.add_argument("--to-path", default="")
    r.add_argument("--to-version", required=True)
    pv = sub.add_parser("previous")
    pv.add_argument("--log", required=True)
    vc = sub.add_parser("verify-candidate")
    vc.add_argument("--api", required=True)
    vc.add_argument("--expect", required=True, help="candidate model version, or none")
    sr = sub.add_parser("shadow-report")
    sr.add_argument("--since")
    sr.add_argument("--merchant")
    args = parser.parse_args(argv)
    if args.command == "verify-candidate":
        return verify_candidate(args.api, args.expect)
    if args.command == "shadow-report":
        return shadow_report(args.since, args.merchant)
    if args.command == "validate":
        return validate(args.path)
    if args.command == "status":
        print(json.dumps(serving(args.api)))
        return 0
    if args.command == "verify":
        return verify(args.api, args.expect)
    if args.command == "record":
        return record(args.log, args.action, args.from_path, args.to_path, args.to_version, args.from_version)
    return previous(args.log)


if __name__ == "__main__":
    sys.exit(main())

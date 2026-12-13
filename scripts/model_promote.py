"""Model promotion helper (Phase 7). Used by scripts/model_promote.sh; see docs/OPERATIONS.md, "Model promotion and rollback".

    python -m scripts.model_promote validate <bundle-dir>          # in the API image: the API's own startup checks
    python3 scripts/model_promote.py status --api URL               # which model the running API serves
    python3 scripts/model_promote.py verify --api URL --expect V    # exit 1 unless the API serves V ("rules-only" = none)
    python3 scripts/model_promote.py record --log FILE --action promote --from-path P --to-path Q --to-version V
    python3 scripts/model_promote.py previous --log FILE            # path to roll back to (empty = rules-only)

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
    args = parser.parse_args(argv)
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

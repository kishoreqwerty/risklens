#!/bin/sh
# Model promotion/rollback drill (Phase 7) on a disposable Compose project. docs/OPERATIONS.md, "Model promotion and
# rollback". Uses the real procedure (scripts/model_promote.sh) against an isolated copy of the stack:
#
#   project risklens-promo-<id> (its own db and api containers, network and data volume; API on a free local port),
#   two disposable valid bundles A and B plus two invalid candidates in artifacts/promotion-drill/<id>/.
#
#   stage 0  rules-only default: a transaction gets model status "unavailable" (MODEL_NOT_CONFIGURED)
#   stage 1  promote A, submit a transaction        -> scored by A
#   stage 2  promote B, submit a transaction        -> scored by B
#   stage 3  rollback,  submit a transaction        -> scored by A again
#   reread   the three stage 1-3 transactions: stored version, scores and thresholds unchanged (API and SQL)
#   invalid  promote a tampered and an incompatible bundle: refused with an error, API not recreated, still A,
#            and a new transaction is scored by A
#
# Outage per switch is measured by polling /health/ready every 0.1 s. Results go to a private temporary
# directory. The development stack, its volumes, artifacts/models and the live ledger are never touched.
# Everything created is removed at the end (KEEP=1 keeps it). Exit 0 only if every check passed.
set -u
cd "$(dirname "$0")/.."
REPO=$(pwd)
SUFFIX=$(python3 -c "import secrets; print(secrets.token_hex(4))")
export COMPOSE_PROJECT_NAME="risklens-promo-$SUFFIX"
[ "$COMPOSE_PROJECT_NAME" != risklens ] || exit 2
export API_PORT=$(python3 -c "import socket; s=socket.socket(); s.bind(('127.0.0.1', 0)); print(s.getsockname()[1])")
export API_URL="http://127.0.0.1:$API_PORT"
D="artifacts/promotion-drill/$SUFFIX"
export PROMOTION_LOG="$D/promotions.jsonl"
OUT=$(mktemp -d "${TMPDIR:-/tmp}/risklens-promotion.XXXXXX"); chmod 700 "$OUT"
unset MODEL_BUNDLE_PATH
FAILED=""
log() { echo "$(date -u +%H:%M:%S) $*" | tee -a "$OUT/events.log"; }
check() { if [ "$2" = true ]; then log "check: $1"; else log "CHECK FAILED: $1"; FAILED="$FAILED|$1"; fi; }
jq_() { python3 -c "import json,sys; d=json.load(open(sys.argv[1])); print(eval(sys.argv[2], {}, {'d': d}))" "$1" "$2"; }

cleanup() {
  docker compose logs api > "$OUT/log-api.txt" 2>&1
  if [ "${KEEP:-0}" = 1 ]; then log "KEEP=1: project $COMPOSE_PROJECT_NAME and $D kept"; return; fi
  docker compose down -v --remove-orphans >/dev/null 2>&1
  docker image rm "$COMPOSE_PROJECT_NAME-api" >/dev/null 2>&1
  rm -rf "$D"; rmdir artifacts/promotion-drill 2>/dev/null
  log "drill project, image and bundles removed; results in $OUT"
}
trap cleanup EXIT INT TERM

probe_start() {  # label: poll /health/ready every 0.1 s until the stop file exists
  rm -f "$OUT/probe-$1.stop"
  python3 - "$API_URL" "$OUT/probe-$1.jsonl" "$OUT/probe-$1.stop" <<'EOF' &
import json, os, sys, time, urllib.request
url, out, stop = sys.argv[1:]
with open(out, "w") as f:
    while not os.path.exists(stop):
        t = time.time()
        try:
            ok = urllib.request.urlopen(url + "/health/ready", timeout=1).status == 200
        except Exception:
            ok = False
        f.write(json.dumps({"t": t, "ok": ok}) + "\n"); f.flush()
        time.sleep(max(0, 0.1 - (time.time() - t)))
EOF
  PROBE_PID=$!
}
probe_stop() {  # label -> longest run of failed polls (seconds) and failed/total
  touch "$OUT/probe-$1.stop"; wait "$PROBE_PID" 2>/dev/null
  python3 - "$OUT/probe-$1.jsonl" <<'EOF'
import json, sys
rows = [json.loads(l) for l in open(sys.argv[1])]
gap, start, longest = 0, None, 0.0
for r in rows:
    if not r["ok"] and start is None: start = r["t"]
    if r["ok"] and start is not None: longest = max(longest, r["t"] - start); start = None
if start is not None: longest = max(longest, rows[-1]["t"] - start)
print(f"{longest:.2f}s unavailable (longest gap), {sum(not r['ok'] for r in rows)}/{len(rows)} polls failed")
EOF
}
submit() {  # label -> writes $OUT/tx-<label>.json
  docker compose exec -T api python -m scripts.model_promotion_drill submit --label "$1" > "$OUT/tx-$1.json" 2>> "$OUT/events.log"
}
version_of() { jq_ "$OUT/tx-$1.json" "(d['decision'].get('model_assessment') or {}).get('model_version')"; }
status_of() { jq_ "$OUT/tx-$1.json" "(d['decision'].get('model_assessment') or {}).get('status')"; }
scored_by() {  # label expected-version: scored, version, probability present, anomaly in shadow
  jq_ "$OUT/tx-$1.json" "str(d['http_status'] == 201 and (a := d['decision']['model_assessment'])['status'] == 'scored' and a['model_version'] == '$2' and a['fraud_probability'] is not None and a['anomaly_score'] is not None and a['anomaly_policy_enabled'] is False).lower()"
}
switch() {  # label, then wrapper args
  label=$1; shift
  probe_start "$label"
  t0=$(python3 -c 'import time; print(time.time())')
  ./scripts/model_promote.sh "$@" > "$OUT/switch-$label.log" 2>&1; rc=$?
  t1=$(python3 -c 'import time; print(time.time())')
  sleep 1
  outage=$(probe_stop "$label")
  log "$label: model_promote.sh $* -> exit $rc in $(python3 -c "print(f'{$t1 - $t0:.1f}')") s; $outage"
  return $rc
}

log "drill $SUFFIX: project $COMPOSE_PROJECT_NAME, API $API_URL, bundles $D, results $OUT"
docker compose build -q api >> "$OUT/events.log" 2>&1 || { log "build failed"; exit 1; }
docker run --rm -v "$REPO":/app -e PYTHONDONTWRITEBYTECODE=1 "$COMPOSE_PROJECT_NAME-api" \
  python -m scripts.model_promotion_drill make-bundles --out "$D" --tag "$SUFFIX" > "$OUT/bundles.json" || { log "bundle build failed"; exit 1; }
A=$(jq_ "$OUT/bundles.json" "d['a']"); B=$(jq_ "$OUT/bundles.json" "d['b']")
log "bundles: A=$A B=$B (+ invalid-checksum, invalid-schema)"
docker compose up -d --wait db >> "$OUT/events.log" 2>&1 || exit 1
docker compose run --rm -T api python -m app.database >> "$OUT/events.log" 2>&1 || { log "migration failed"; exit 1; }
docker compose up -d --wait api >> "$OUT/events.log" 2>&1 || { log "API did not start"; exit 1; }

# ---- Stage 0: rules-only default ------------------------------------------------------------------------------
python3 scripts/model_promote.py verify --api "$API_URL" --expect rules-only > "$OUT/stage0-status.json" 2>&1
check "stage 0: API serves rules-only (MODEL_NOT_CONFIGURED)" "$([ $? -eq 0 ] && echo true || echo false)"
submit 0
check "stage 0: transaction model status $(status_of 0), reason $(jq_ "$OUT/tx-0.json" "d['decision']['model_assessment']['fallback_reason']")" \
  "$(jq_ "$OUT/tx-0.json" "str(d['decision']['model_assessment']['status'] == 'unavailable' and d['decision']['model_assessment']['fallback_reason'] == 'MODEL_NOT_CONFIGURED').lower()")"

# ---- Stages 1-3: A -> B -> A ------------------------------------------------------------------------------------
switch promote-a promote "$D/bundle-a"; check "promote A succeeded" "$([ $? -eq 0 ] && echo true || echo false)"
submit A1; check "stage 1: transaction scored by $(version_of A1) (anomaly in shadow)" "$(scored_by A1 "$A")"
switch promote-b promote "$D/bundle-b"; check "promote B succeeded" "$([ $? -eq 0 ] && echo true || echo false)"
submit B; check "stage 2: transaction scored by $(version_of B)" "$(scored_by B "$B")"
switch rollback rollback; check "rollback succeeded" "$([ $? -eq 0 ] && echo true || echo false)"
submit A2; check "stage 3: transaction scored by $(version_of A2)" "$(scored_by A2 "$A")"

# ---- Reread: decision-time versions and scores unchanged ----------------------------------------------------------
IDS="$(jq_ "$OUT/tx-A1.json" "d['decision']['transaction_id']") $(jq_ "$OUT/tx-B.json" "d['decision']['transaction_id']") $(jq_ "$OUT/tx-A2.json" "d['decision']['transaction_id']")"
docker compose exec -T api python -m scripts.model_promotion_drill reread $IDS > "$OUT/reread.json"
docker compose exec -T db psql -U risklens -d risklens -At -F '|' -c "SELECT id, decision->'model_assessment'->>'model_version',
  decision->'model_assessment'->>'fraud_probability', decision->'model_assessment'->>'anomaly_score' FROM transactions
  WHERE id::text IN ('$(echo $IDS | sed "s/ /','/g")') ORDER BY created_at" > "$OUT/reread-sql.txt"
same=$(python3 - "$OUT" <<'EOF'
import json, sys
out = sys.argv[1]
original = [json.load(open(f"{out}/tx-{l}.json"))["decision"] for l in ("A1", "B", "A2")]
reread = [r["decision"] for r in json.load(open(f"{out}/reread.json"))]
sql = {line.split("|")[0]: line.split("|")[1:] for line in open(f"{out}/reread-sql.txt").read().split()}
ok = len(reread) == 3 and all(o == r for o, r in zip(original, reread))
for o in original:
    a = o["model_assessment"]
    ok = ok and sql[o["transaction_id"]][0] == a["model_version"] and float(sql[o["transaction_id"]][1]) == a["fraud_probability"]
print(str(ok).lower())
EOF
)
check "reread after rollback: all three stored decisions (version, scores, thresholds, reasons) identical to the original responses (API and SQL)" "$same"

# ---- Failure path: invalid candidates ------------------------------------------------------------------------------
for bad in invalid-checksum invalid-schema; do
  before=$(docker compose ps -q api | xargs docker inspect -f '{{.Id}} {{.State.StartedAt}}')
  switch "$bad" promote "$D/$bad"; rc=$?
  after=$(docker compose ps -q api | xargs docker inspect -f '{{.Id}} {{.State.StartedAt}}')
  reason=$(grep -m1 "INVALID candidate" "$OUT/switch-$bad.log" | cut -c1-220)
  check "$bad: refused (exit $rc): $reason" "$([ $rc -ne 0 ] && grep -q 'REFUSED' "$OUT/switch-$bad.log" && echo true || echo false)"
  check "$bad: API container not recreated" "$([ "$before" = "$after" ] && echo true || echo false)"
  python3 scripts/model_promote.py verify --api "$API_URL" --expect "$A" > "$OUT/after-$bad.json" 2>&1
  check "$bad: API still reports $A" "$([ $? -eq 0 ] && echo true || echo false)"
  submit "after-$bad"; check "$bad: next transaction scored by $(version_of "after-$bad")" "$(scored_by "after-$bad" "$A")"
done

python3 - "$OUT" "$A" "$B" "$FAILED" <<'EOF'
import json, sys
out, a, b, failed = sys.argv[1:]
labels = ["0", "A1", "B", "A2", "after-invalid-checksum", "after-invalid-schema"]
txs = {l: json.load(open(f"{out}/tx-{l}.json"))["decision"] for l in labels}
summary = {"bundle_a": a, "bundle_b": b, "failed": [f for f in failed.split("|") if f],
           "transactions": {l: {"transaction_id": t["transaction_id"], "decision": t["decision"],
                                **{k: (t.get("model_assessment") or {}).get(k) for k in
                                   ("status", "model_version", "fraud_probability", "anomaly_score",
                                    "fraud_review_threshold", "anomaly_policy_enabled", "fallback_reason")}}
                            for l, t in txs.items()}}
open(f"{out}/summary.json", "w").write(json.dumps(summary, indent=2) + "\n")
EOF
cp "$PROMOTION_LOG" "$OUT/promotions.jsonl" 2>/dev/null
if [ -n "$FAILED" ]; then log "DRILL FAILED"; exit 1; fi
log "DRILL PASSED"

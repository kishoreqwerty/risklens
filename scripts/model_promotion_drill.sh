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
#   shadow   with A serving, score B in shadow (model_promote.sh shadow): same features, paired scores, 75,000
#            transactions where A reviews and B would allow (B cannot change the decision), report and overhead;
#            then an invalid candidate and a candidate that fails at request time (drill-only fault hook):
#            A's decision is still served and stored, and the failure shows in /health/model; then shadow-off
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
jq_() { python3 -c "import json,sys; d=json.load(open(sys.argv[1])); print(eval(sys.argv[2], {'d': d}))" "$1" "$2"; }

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
F=$(jq_ "$OUT/bundles.json" "d['faulty']")
log "bundles: A=$A B=$B (+ invalid-checksum, invalid-schema, candidate-faulty)"
# Drill-only fault injection for the candidate-failure case, mounted into this project's API only through a
# Compose override: a bundle whose version ends in "-faulty" passes its startup probe, then raises on every score.
mkdir -p "$D/hooks"
cat > "$D/hooks/sitecustomize.py" <<'HOOK'
import os
import sys

sys.path.append(os.getcwd())  # site runs before the working directory (/app) is on sys.path
import ml.registry as _registry  # noqa: E402

_original, _probed = _registry.Bundle.fraud_probability, set()


def _fraud_probability(self, matrix):
    if str(self.manifest.get("model_version", "")).endswith("-faulty"):
        if id(self) in _probed:
            raise RuntimeError("drill fault injection: candidate inference failed")
        _probed.add(id(self))  # the load-time probe succeeds, so the bundle loads
    return _original(self, matrix)


_registry.Bundle.fraud_probability = _fraud_probability
HOOK
cat > "$D/compose.override.yaml" <<OVERRIDE
services:
  api:
    environment:
      PYTHONPATH: /drill-hooks
    volumes:
      - ./$D/hooks:/drill-hooks:ro
OVERRIDE
export COMPOSE_FILE="compose.yaml:$D/compose.override.yaml"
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

# ---- Candidate shadow scoring: A serves, B shadows -------------------------------------------------------------------
cand() {  # label -> stored candidate_assessment JSON (empty when NULL)
  docker compose exec -T db psql -U risklens -d risklens -At -c \
    "SELECT candidate_assessment FROM transactions WHERE id = '$(jq_ "$OUT/tx-$1.json" "d['decision']['transaction_id']")'"
}
cand_field() { cand "$1" | python3 -c "import json,sys; c=json.load(sys.stdin); print(c.get('$2'))"; }
SINCE=$(docker compose exec -T db psql -U risklens -d risklens -At -c "SELECT now()")
switch shadow-b shadow "$D/bundle-b"; rc=$?
check "shadow B enabled with A still serving (exit $rc)" "$([ $rc -eq 0 ] && echo true || echo false)"
python3 scripts/model_promote.py verify-candidate --api "$API_URL" --expect "$B" > "$OUT/shadow-health.json" 2>&1
check "/health/model: serving $A, candidate $B loaded" "$([ $? -eq 0 ] && echo true || echo false)"
for amount in 30000 75000 150000; do for i in 1 2; do
  docker compose exec -T api python -m scripts.model_promotion_drill submit --label "shadow-$amount-$i" --amount "$amount" \
    > "$OUT/tx-shadow-$amount-$i.json" 2>> "$OUT/events.log"
  check "shadow $amount #$i: decision $(jq_ "$OUT/tx-shadow-$amount-$i.json" "d['decision']['decision']") scored by $(version_of "shadow-$amount-$i"); candidate would $(cand_field "shadow-$amount-$i" would_decide)" \
    "$(scored_by "shadow-$amount-$i" "$A")"
done; done
docker compose exec -T api python -m scripts.model_promotion_drill submit-batch --label lat-shadow --n 20 > "$OUT/latency-shadow.json"
./scripts/model_promote.sh shadow-report --since "$SINCE" > "$OUT/shadow-report.json" 2>> "$OUT/events.log"
python3 - "$OUT" "$A" "$B" > "$OUT/shadow-checks.txt" <<'CHECKS'
import json, sys
out, a, b = sys.argv[1:]
r = json.load(open(f"{out}/shadow-report.json"))
pairs = [p for p in r["pairs"] if p["candidate_status"] == "scored"]


def above(p, who):
    return p[f"{who}_probability"] >= p[f"{who}_threshold"]


def own_policy(p):  # what the serving model alone decides below the 100,000 rule threshold
    return "review" if above(p, "serving") else "allow"


opposite = [p for p in pairs if above(p, "serving") != above(p, "candidate")]
checks = {
    "all_pairs_scored_by_both": len(pairs) == r["transactions"] and len(pairs) > 0
    and all(p["serving_version"] == a and p["candidate_version"] == b for p in pairs),
    "same_features_for_every_pair": r["same_features"] == len(pairs) and r["different_features"] == 0,
    "opposite_sides_present": len(opposite) >= 2,
    "candidate_never_changed_a_decision": all(p["decision"] == own_policy(p) and p["agrees"] is False
                                              for p in opposite),
}
print(json.dumps({"checks": checks, "pairs": len(pairs), "opposite_sides": len(opposite),
                  "decision_disagreements": r["decision_disagreements"], "candidate_status": r["candidate_status"],
                  "candidate_latency_ms": r["candidate_latency_ms"]}))
CHECKS
for name in all_pairs_scored_by_both same_features_for_every_pair opposite_sides_present candidate_never_changed_a_decision; do
  check "shadow report: $name" "$(jq_ "$OUT/shadow-checks.txt" "str(d['checks']['$name']).lower()")"
done
log "shadow report: $(jq_ "$OUT/shadow-checks.txt" "dict((k, d[k]) for k in ['pairs', 'opposite_sides', 'decision_disagreements', 'candidate_status', 'candidate_latency_ms'])")"

# Invalid candidate: the wrapper refuses it; loaded directly (a misconfiguration), the API isolates it.
./scripts/model_promote.sh shadow "$D/invalid-checksum" > "$OUT/shadow-invalid-gate.log" 2>&1; rc=$?
check "wrapper refuses an invalid candidate (exit $rc)" "$([ $rc -ne 0 ] && grep -q REFUSED "$OUT/shadow-invalid-gate.log" && echo true || echo false)"
MODEL_BUNDLE_PATH="$D/bundle-a" MODEL_CANDIDATE_BUNDLE_PATH="$D/invalid-checksum" docker compose up -d --wait api >> "$OUT/events.log" 2>&1
python3 scripts/model_promote.py status --api "$API_URL" > "$OUT/health-invalid-candidate.json"
check "invalid candidate loaded directly: serving $(jq_ "$OUT/health-invalid-candidate.json" "d['model_version']"), candidate $(jq_ "$OUT/health-invalid-candidate.json" "d['candidate']['reason']"): $(jq_ "$OUT/health-invalid-candidate.json" "d['candidate']['error'][:80]")" \
  "$(jq_ "$OUT/health-invalid-candidate.json" "str(d['model_version'] == '$A' and d['candidate']['status'] == 'unavailable').lower()")"
submit cand-invalid; check "invalid candidate: transaction still scored by $(version_of cand-invalid) and stored" "$(scored_by cand-invalid "$A")"
check "invalid candidate: stored candidate record $(cand_field cand-invalid status) / $(cand_field cand-invalid reason)" \
  "$([ "$(cand_field cand-invalid reason)" = CANDIDATE_LOAD_FAILED ] && echo true || echo false)"

# Candidate that loads but fails at request time.
MODEL_BUNDLE_PATH="$D/bundle-a" MODEL_CANDIDATE_BUNDLE_PATH="$D/candidate-faulty" docker compose up -d --wait api >> "$OUT/events.log" 2>&1
python3 scripts/model_promote.py verify-candidate --api "$API_URL" --expect "$F" > /dev/null 2>&1
check "faulty candidate loads ($F)" "$([ $? -eq 0 ] && echo true || echo false)"
for i in 1 2; do
  submit "cand-faulty-$i"
  check "faulty candidate #$i: transaction scored by $(version_of "cand-faulty-$i"), decision $(jq_ "$OUT/tx-cand-faulty-$i.json" "d['decision']['decision']")" "$(scored_by "cand-faulty-$i" "$A")"
done
check "faulty candidate: stored record $(cand_field cand-faulty-1 status) / $(cand_field cand-faulty-1 reason)" \
  "$([ "$(cand_field cand-faulty-1 reason)" = CANDIDATE_SCORING_ERROR ] && echo true || echo false)"
python3 scripts/model_promote.py status --api "$API_URL" > "$OUT/health-faulty-candidate.json"
check "faulty candidate visible in /health/model: counts $(jq_ "$OUT/health-faulty-candidate.json" "d['candidate']['counts']"), last_error '$(jq_ "$OUT/health-faulty-candidate.json" "d['candidate']['last_error']")'" \
  "$(jq_ "$OUT/health-faulty-candidate.json" "str(d['candidate']['counts']['error'] == 2 and 'fault injection' in d['candidate']['last_error']).lower()")"

# Shadow off: no candidate record; request latency without a candidate for comparison.
switch shadow-off shadow-off; rc=$?
check "shadow-off (exit $rc)" "$([ $rc -eq 0 ] && echo true || echo false)"
submit after-shadow-off
check "after shadow-off: transaction scored by $(version_of after-shadow-off) with no candidate record" \
  "$([ "$(scored_by after-shadow-off "$A")" = true ] && [ -z "$(cand after-shadow-off)" ] && echo true || echo false)"
docker compose exec -T api python -m scripts.model_promotion_drill submit-batch --label lat-off --n 20 > "$OUT/latency-off.json"
log "request latency (client, 20 sequential after warm-up): with candidate median $(jq_ "$OUT/latency-shadow.json" "d['median_ms']") ms, p90 $(jq_ "$OUT/latency-shadow.json" "d['p90_ms']") ms; without: median $(jq_ "$OUT/latency-off.json" "d['median_ms']") ms, p90 $(jq_ "$OUT/latency-off.json" "d['p90_ms']") ms"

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
report = json.load(open(f"{out}/shadow-report.json"))
summary["shadow"] = {
    "checks": json.load(open(f"{out}/shadow-checks.txt")),
    "pairs": [{k: p[k] for k in ("decision", "serving_probability", "candidate_probability", "would_decide", "agrees",
                                  "same_features", "latency_ms")} for p in report["pairs"]],
    "latency_with_candidate": json.load(open(f"{out}/latency-shadow.json")),
    "latency_without_candidate": json.load(open(f"{out}/latency-off.json")),
    "invalid_candidate_health": json.load(open(f"{out}/health-invalid-candidate.json"))["candidate"],
    "faulty_candidate_health": json.load(open(f"{out}/health-faulty-candidate.json"))["candidate"],
}
for k in ("latency_with_candidate", "latency_without_candidate"):
    summary["shadow"][k].pop("transaction_ids", None)
open(f"{out}/summary.json", "w").write(json.dumps(summary, indent=2) + "\n")
EOF
cp "$PROMOTION_LOG" "$OUT/promotions.jsonl" 2>/dev/null
if [ -n "$FAILED" ]; then log "DRILL FAILED"; exit 1; fi
log "DRILL PASSED"

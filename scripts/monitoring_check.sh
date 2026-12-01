#!/bin/sh
# Controlled, isolated monitoring check (Phase 6). Nothing here touches the development database or
# your running services.
#
# Starts per-run containers on the Compose network: an API and a *fake-provider* investigation worker
# (both with METRICS_PORT=9100) against the risklens_test database with two generated merchants (keys
# never printed), a Prometheus scraping only those two every 2 s, and a Grafana provisioned with the
# repository dashboard. It then drives known traffic (synthetic transactions, API errors, fake
# investigations and a question, and one job requested for other versions so the worker refuses it),
# queries Prometheus, checks that no label value looks like an ID, key or merchant, loads the Grafana
# dashboard and screenshots it, and writes artifacts/monitoring/<timestamp>/report.json.
# Cleanup removes this run's containers and the generated merchants' rows only.
#
# Needs: `docker compose up -d --wait db api`, a built risklens-api image, the risklens_test database,
# dashboard/node_modules with Playwright Chromium (for the screenshot), and free localhost ports
# MON_API_PORT (8002), MON_PROM_PORT (9091) and MON_GRAFANA_PORT (3001).
set -u
cd "$(dirname "$0")/.."
API_PORT="${MON_API_PORT:-8002}"; PROM_PORT="${MON_PROM_PORT:-9091}"; GRAFANA_PORT="${MON_GRAFANA_PORT:-3001}"; JAEGER_PORT="${MON_JAEGER_PORT:-16687}"
for port in "$API_PORT" "$PROM_PORT" "$GRAFANA_PORT" "$JAEGER_PORT"; do
  if python3 -c "import socket, sys; socket.create_connection(('127.0.0.1', int(sys.argv[1])), timeout=1).close()" "$port" 2>/dev/null; then
    echo "Port $port on 127.0.0.1 is in use; set MON_API_PORT / MON_PROM_PORT / MON_GRAFANA_PORT." >&2
    exit 2
  fi
done
STATE=$(mktemp -d "${TMPDIR:-/tmp}/risklens-mon.XXXXXX")
NET=$(docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}}{{end}}' $(docker compose ps -q db))
TEST_URL="$(docker compose exec -T api python -c "import os; from psycopg.conninfo import make_conninfo; print(make_conninfo(os.environ['DATABASE_URL'], dbname='risklens_test'))")"
SUFFIX=$(python3 -c "import secrets; print(secrets.token_hex(4))")
MA="mon-a-$SUFFIX"; MB="mon-b-$SUFFIX"
KA=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))"); KB=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")
KEYS="{\"$MA\":\"$KA\",\"$MB\":\"$KB\"}"
API="risklens-mon-api-$SUFFIX"; WORKER="risklens-mon-worker-$SUFFIX"; PROM="risklens-mon-prom-$SUFFIX"; GRAF="risklens-mon-grafana-$SUFFIX"; JAEGER="risklens-mon-jaeger-$SUFFIX"
TRACE_ENV="-e RISKLENS_TRACING=otlp -e OTEL_EXPORTER_OTLP_ENDPOINT=http://$JAEGER:4318"
OUT="artifacts/monitoring/$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$OUT" "$STATE/provisioning/datasources" "$STATE/provisioning/dashboards"
cleanup() {
  docker rm -f "$API" "$WORKER" "$PROM" "$GRAF" "$JAEGER" >/dev/null 2>&1
  docker run --rm --network "$NET" -e DATABASE_URL="$TEST_URL" risklens-api python -c "
import os, psycopg
with psycopg.connect(os.environ['DATABASE_URL'], autocommit=True) as c:
    m = ['$MA', '$MB']
    jobs = [str(r[0]) for r in c.execute('SELECT id FROM investigation_jobs WHERE merchant_id = ANY(%s)', (m,))]
    for t in ('checkpoint_writes', 'checkpoint_blobs', 'checkpoints'):
        if c.execute('SELECT to_regclass(%s)', (t,)).fetchone()[0]:
            c.execute(f'DELETE FROM {t} WHERE thread_id = ANY(%s)', (jobs,))
    c.execute('DELETE FROM provider_calls WHERE job_id::text = ANY(%s)', (jobs,))
    for t in ('investigation_jobs', 'review_cases', 'consumer_processed_events', 'outbox_events', 'audit_records', 'transactions'):
        c.execute(f'DELETE FROM {t} WHERE merchant_id = ANY(%s)', (m,))
print('monitoring-check data removed')"
  rm -rf "$STATE"
}
trap cleanup EXIT

cat > "$STATE/prometheus.yml" <<EOF
global: {scrape_interval: 2s, evaluation_interval: 2s}
scrape_configs:
  - job_name: api
    static_configs: [{targets: ["$API:9100"]}]
  - job_name: investigation-worker
    static_configs: [{targets: ["$WORKER:9100"]}]
EOF
sed "s#http://prometheus:9090#http://$PROM:9090#" monitoring/grafana/provisioning/datasources/prometheus.yml > "$STATE/provisioning/datasources/prometheus.yml"
cp monitoring/grafana/provisioning/dashboards/risklens.yml "$STATE/provisioning/dashboards/"

docker run --rm --network "$NET" -e DATABASE_URL="$TEST_URL" -e MERCHANT_API_KEYS="$KEYS" risklens-api python -m app.database
docker run -d --name "$JAEGER" --network "$NET" -p "127.0.0.1:$JAEGER_PORT:16686" jaegertracing/jaeger:2.23.0 >/dev/null || exit 1
docker run -d --name "$API" --network "$NET" -p "127.0.0.1:$API_PORT:8000" -e DATABASE_URL="$TEST_URL" \
  -e MERCHANT_API_KEYS="$KEYS" -e METRICS_PORT=9100 $TRACE_ENV risklens-api >/dev/null || exit 1
docker run -d --name "$PROM" --network "$NET" -p "127.0.0.1:$PROM_PORT:9090" -v "$STATE/prometheus.yml:/etc/prometheus/prometheus.yml:ro" \
  prom/prometheus:v3.16.0 --config.file=/etc/prometheus/prometheus.yml >/dev/null || exit 1
docker run -d --name "$GRAF" --network "$NET" -p "127.0.0.1:$GRAFANA_PORT:3000" \
  -e GF_AUTH_ANONYMOUS_ENABLED=true -e GF_AUTH_ANONYMOUS_ORG_ROLE=Viewer -e GF_AUTH_DISABLE_LOGIN_FORM=true \
  -e GF_AUTH_BASIC_ENABLED=false -e GF_ANALYTICS_REPORTING_ENABLED=false -e GF_ANALYTICS_CHECK_FOR_UPDATES=false \
  -v "$STATE/provisioning:/etc/grafana/provisioning:ro" -v "$PWD/monitoring/grafana/dashboards:/var/lib/grafana/dashboards:ro" \
  grafana/grafana:13.3.2 >/dev/null || exit 1
for i in $(seq 1 60); do curl -sf "http://127.0.0.1:$API_PORT/health/ready" >/dev/null && break; sleep 1; done

# Traffic: synthetic transactions for both merchants, then cases.
docker run --rm --network "$NET" -e DEMO_API_KEY="$KA" risklens-api python -m scripts.seed_dashboard_demo --base-url "http://$API:8000" --prefix mona
docker run --rm --network "$NET" -e DEMO_API_KEY="$KB" risklens-api python -m scripts.seed_dashboard_demo --base-url "http://$API:8000" --prefix monb --accounts 1
docker run --rm --network "$NET" -e DATABASE_URL="$TEST_URL" -e MERCHANT_API_KEYS="$KEYS" risklens-api python -m streaming.cases --reconcile
# One job requested for other versions (as an outdated API would), which the worker must refuse.
docker run --rm --network "$NET" -e DATABASE_URL="$TEST_URL" risklens-api python -c "
import os, uuid, psycopg
from psycopg.types.json import Jsonb
with psycopg.connect(os.environ['DATABASE_URL'], autocommit=True) as c:
    case = c.execute(\"SELECT id, transaction_id FROM review_cases WHERE merchant_id=%s ORDER BY created_at DESC LIMIT 1\", ('$MB',)).fetchone()
    c.execute(\"INSERT INTO investigation_jobs (id, merchant_id, case_id, transaction_id, kind, dedup_key, request_hash, requested_versions) VALUES (%s,%s,%s,%s,'investigation',%s,'monitoring-check',%s)\",
              (str(uuid.uuid4()), '$MB', case[0], case[1], 'monitoring-check-' + uuid.uuid4().hex,
               Jsonb({'agent_version': 'react-agent-v1', 'prompt_version': 'investigation-prompt-v1', 'tool_schema_version': 'tools-v1'})))
"
# Failure path with tracing: one investigation run by a one-pass worker with no provider (PROVIDER_DISABLED),
# before the fake worker starts, so the failure is part of a traced API -> worker flow.
FAIL_CASE=$(curl -sf -H "X-API-Key: $KB" "http://127.0.0.1:$API_PORT/v1/cases?decision=review&limit=1" | python3 -c "import sys, json; print(json.load(sys.stdin)[0]['case_id'])")
curl -sf -X POST -H "X-API-Key: $KB" "http://127.0.0.1:$API_PORT/v1/cases/$FAIL_CASE/investigations" >/dev/null
docker run --rm --network "$NET" -e DATABASE_URL="$TEST_URL" -e INVESTIGATION_PROVIDER=disabled -e LANGSMITH_TRACING=false $TRACE_ENV \
  risklens-api python -c "
from observability import tracing; tracing.configure('risklens-investigation-worker')
from investigation.settings import InvestigationSettings; from investigation.worker import Worker
w = Worker(InvestigationSettings()); print('disabled worker pass:', (w.run_once() or {}).get('reason')); w.close()"
docker run -d --name "$WORKER" --network "$NET" -e DATABASE_URL="$TEST_URL" -e INVESTIGATION_PROVIDER=fake \
  -e INVESTIGATION_POLL_SECONDS=0.5 -e LANGSMITH_TRACING=false -e METRICS_PORT=9100 $TRACE_ENV risklens-api \
  python -m investigation.worker >/dev/null || exit 1
MON_JAEGER="http://127.0.0.1:$JAEGER_PORT" MON_API="http://127.0.0.1:$API_PORT" MON_PROM="http://127.0.0.1:$PROM_PORT" MON_GRAFANA="http://127.0.0.1:$GRAFANA_PORT" \
  MON_KA="$KA" MON_MERCHANTS="$MA,$MB" MON_OUT="$OUT" MON_KEYS_JSON="$KEYS" python3 - <<'PY'
import json, os, re, time, urllib.error, urllib.parse, urllib.request
api, prom, grafana, out = os.environ["MON_API"], os.environ["MON_PROM"], os.environ["MON_GRAFANA"], os.environ["MON_OUT"]
key = os.environ["MON_KA"]
secrets = list(json.loads(os.environ["MON_KEYS_JSON"]).values()) + os.environ["MON_MERCHANTS"].split(",")

def call(method, path, key=key, body=None, headers=None):
    request = urllib.request.Request(api + path, method=method, data=json.dumps(body).encode() if body else None,
                                     headers={"X-API-Key": key, "Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=10) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, None

traffic = {"errors_401": 0, "errors_404": 0, "errors_422": 0, "investigations": 0, "questions": 0}
for _ in range(3):
    traffic["errors_401"] += call("GET", "/v1/cases", key="not-a-valid-key")[0] == 401
for _ in range(2):
    traffic["errors_404"] += call("GET", "/v1/cases/00000000-0000-0000-0000-000000000000")[0] == 404
for _ in range(2):
    traffic["errors_422"] += call("POST", "/v1/transactions", body={"amount_minor": -1}, headers={"Idempotency-Key": "x"})[0] == 422
_, cases = call("GET", "/v1/cases?decision=review&limit=3")
jobs = []
for case in cases:
    status, job = call("POST", f"/v1/cases/{case['case_id']}/investigations")
    traffic["investigations"] += status in (200, 202)
    jobs.append((case["case_id"], job["job_id"], "investigations"))
status, job = call("POST", f"/v1/cases/{cases[0]['case_id']}/questions", body={"intent": "guidance", "question": "What should I check for a high-value purchase?"},
                   headers={"Idempotency-Key": "monitoring-question"})
traffic["questions"] += status in (200, 202)
jobs.append((cases[0]["case_id"], job["job_id"], "questions"))
deadline = time.time() + 90
while time.time() < deadline:
    states = [call("GET", f"/v1/cases/{c}/{kind}/{j}")[1]["status"] for c, j, kind in jobs]
    if all(s in ("completed", "incomplete", "failed") for s in states):
        break
    time.sleep(1)
traffic["job_states"] = states
time.sleep(8)  # several 2 s scrapes after the last activity

def q(expr):
    with urllib.request.urlopen(f"{prom}/api/v1/query?" + urllib.parse.urlencode({"query": expr}), timeout=10) as r:
        return [{"labels": {k: v for k, v in s["metric"].items() if k not in ("instance",)}, "value": float(s["value"][1])}
                for s in json.loads(r.read())["data"]["result"]]

queries = {
    "targets_up": "up",
    "http_requests_by_route_status": 'sum by (route, status_class) (risklens_http_requests_total)',
    "http_p95_seconds_by_route": 'histogram_quantile(0.95, sum by (le, route) (rate(risklens_http_request_duration_seconds_bucket[5m])))',
    "decisions": 'sum by (decision, model_status, fallback_reason) (risklens_decisions_total)',
    "outbox_pending": "risklens_outbox_pending_events",
    "outbox_oldest_pending_age_seconds": "risklens_outbox_oldest_pending_age_seconds",
    "jobs_by_state_provider": 'sum by (kind, status, provider_class) (risklens_investigation_jobs)',
    "queue_oldest_age_seconds": "risklens_investigation_queue_oldest_age_seconds",
    "version_mismatch_jobs": "risklens_investigation_version_mismatch_jobs",
    "worker_refused_jobs": "risklens_investigation_jobs_refused_total",
    "worker_runs": 'sum by (kind, provider_class, status, reason) (risklens_investigation_runs_total)',
    "http_mean_seconds_by_route": 'sum by (route) (risklens_http_request_duration_seconds_sum) / sum by (route) (risklens_http_request_duration_seconds_count)',
    "worker_duration_mean_seconds": 'sum by (provider_class) (risklens_investigation_duration_seconds_sum) / sum by (provider_class) (risklens_investigation_duration_seconds_count)',
    "queue_wait_mean_seconds": 'sum by (kind) (risklens_investigation_queue_wait_seconds_sum) / sum by (kind) (risklens_investigation_queue_wait_seconds_count)',
    "worker_duration_p95_seconds": 'histogram_quantile(0.95, sum by (le, provider_class) (rate(risklens_investigation_duration_seconds_bucket[5m])))',
    "queue_wait_count": 'sum by (kind) (risklens_investigation_queue_wait_seconds_count)',
    "provider_calls": 'sum by (provider_class, outcome) (risklens_provider_calls_total)',
    "provider_tokens_worker": 'sum by (provider_class, direction, basis) (risklens_provider_tokens_total)',
    "provider_tokens_recorded_db": "risklens_provider_tokens_recorded",
    "live_ledger_series": "risklens_live_ledger_up",
    "database_metrics_up": "risklens_metrics_database_up",
}
results = {name: q(expr) for name, expr in queries.items()}
with urllib.request.urlopen(f"{prom}/api/v1/series?" + urllib.parse.urlencode({"match[]": '{__name__=~"risklens_.+"}'}), timeout=10) as r:
    series = json.loads(r.read())["data"]
values = {v for s in series for k, v in s.items() if k not in ("__name__", "instance", "job")}
uuid = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
label_check = {"series": len(series), "metric_names": len({s["__name__"] for s in series}),
               "distinct_label_values": len(values),
               "uuid_like_values": sorted(v for v in values if uuid.search(v)),
               "secret_or_merchant_values": sum(1 for v in values if v in secrets)}
try:
    with urllib.request.urlopen(f"{grafana}/api/dashboards/uid/risklens-overview", timeout=10) as r:
        dash = json.loads(r.read())
    grafana_check = {"dashboard": dash["dashboard"]["title"], "panels": len(dash["dashboard"]["panels"]),
                     "provisioned": dash["meta"].get("provisioned")}
except Exception as error:  # noqa: BLE001
    grafana_check = {"error": str(error)}
time.sleep(6)  # BatchSpanProcessor exports every few seconds

def jaeger(service):
    """Jaeger v2 query API (/api/v3, OTLP JSON): spans grouped by trace ID."""
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    params = {"query.service_name": service, "query.search_depth": 100,
              "query.start_time_min": (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
              "query.start_time_max": (now + timedelta(minutes=5)).isoformat().replace("+00:00", "Z")}
    with urllib.request.urlopen(os.environ["MON_JAEGER"] + "/api/v3/traces?" + urllib.parse.urlencode(params), timeout=15) as r:
        body = json.loads(r.read())
    traces = {}
    for resource in body.get("result", {}).get("resourceSpans", []):
        service_name = next(a["value"]["stringValue"] for a in resource["resource"]["attributes"] if a["key"] == "service.name")
        for scope in resource.get("scopeSpans", []):
            for sp in scope.get("spans", []):
                attrs = {a["key"]: next(iter(a["value"].values())) for a in sp.get("attributes", [])}
                status = sp.get("status", {})
                traces.setdefault(sp["traceId"], []).append({
                    "service": service_name, "name": sp["name"], "attributes": attrs, "events": sp.get("events", []),
                    "error": status.get("code") in (2, "STATUS_CODE_ERROR"), "status_message": status.get("message")})
    return traces


tracing_check = {"error": None}
try:
    traces = jaeger("risklens-investigation-worker")
    summary = []
    for trace_id, spans_ in traces.items():
        execute = next((s for s in spans_ if s["name"] == "job.execute"), {"attributes": {}})
        summary.append({"services": sorted({s["service"] for s in spans_}), "spans": len(spans_),
                        "operations": sorted({s["name"] for s in spans_}),
                        "job_status": execute["attributes"].get("job.status"),
                        "job_reason": execute["attributes"].get("job.reason"),
                        "execute_error": execute.get("error"), "execute_status_message": execute.get("status_message")})
    all_values = [str(v) for spans_ in traces.values() for s in spans_ for v in s["attributes"].values()]
    tracing_check = {
        "worker_traces": len(traces),
        "cross_process_traces": sum(1 for x in summary if {"risklens-api", "risklens-investigation-worker"} <= set(x["services"])),
        "completed_traces": sum(1 for x in summary if x["job_status"] == "completed"),
        "failed_traces": [x for x in summary if x["job_status"] == "failed"],
        "example_completed": next((x for x in summary if x["job_status"] == "completed"), None),
        "secret_or_merchant_attribute_values": sum(1 for v in all_values if v in secrets),
        "amount_like_attribute_values": sorted({v for v in all_values if re.fullmatch(r"\d+\.\d{2,3}", v)}),
        "spans_with_url_path": sum(1 for spans_ in traces.values() for s in spans_ if "url.path" in s["attributes"]),
        "uuid_attributes_outside_job_and_case_id": sorted({f"{s['name']}:{k}" for spans_ in traces.values()
                                                           for s in spans_ for k, v in s["attributes"].items()
                                                           if uuid.search(str(v)) and k not in ("job.id", "case.id")}),
        "spans_with_events": sum(1 for spans_ in traces.values() for s in spans_ if s.get("events")),
    }
except Exception as error:  # noqa: BLE001
    tracing_check["error"] = str(error)
report = {"traffic": traffic, "results": results, "label_check": label_check, "grafana": grafana_check,
          "tracing": tracing_check,
          "note": "Controlled local scenario: fake provider, risklens_test database, generated merchants; values "
                  "describe this short run only and are not performance measurements. Rate-based quantiles need "
                  "traffic across several scrapes and can be NaN for a run this short; means use sum/count."}
os.makedirs(out, exist_ok=True)
with open(os.path.join(out, "report.json"), "w") as f:
    json.dump(report, f, indent=2)
print(json.dumps({"traffic": traffic, "label_check": label_check, "grafana": grafana_check, "tracing": tracing_check}, indent=2))
PY
STATUS=$?
if [ -x dashboard/node_modules/.bin/playwright ]; then
  cat > "$STATE/shot.mjs" <<EOF
import { chromium } from "@playwright/test";
const browser = await chromium.launch();
// Tall viewport: Grafana only loads panels that are on screen.
const page = await browser.newPage({ viewport: { width: 1600, height: 3400 } });
await page.goto("http://127.0.0.1:$GRAFANA_PORT/d/risklens-overview?orgId=1&from=now-15m&to=now&kiosk");
await page.waitForTimeout(20000);
await page.screenshot({ path: "$PWD/$OUT/grafana.png", fullPage: true });
await browser.close();
EOF
  cp "$STATE/shot.mjs" dashboard/.monitoring-shot.tmp.mjs && (cd dashboard && node .monitoring-shot.tmp.mjs) && echo "screenshot: $OUT/grafana.png"
  rm -f dashboard/.monitoring-shot.tmp.mjs
fi
echo "report: $OUT/report.json"
exit $STATUS

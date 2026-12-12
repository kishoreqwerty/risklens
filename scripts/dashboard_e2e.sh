#!/bin/sh
# Isolated dashboard end-to-end journey (see README, "Analyst dashboard").
#
# Starts its own API container (127.0.0.1:$E2E_API_PORT, default 8001) against the risklens_test
# database with two freshly generated merchants and keys (never printed), seeds synthetic
# transactions, records one real PROVIDER_DISABLED failure, runs the deterministic *fake*
# investigation worker (no paid calls), starts its own Dex identity provider (127.0.0.1:$E2E_DEX_PORT,
# default 5557) with three generated analysts (viewer and analyst for merchant A, analyst for merchant B;
# passwords are written to a mode-600 file in the run's temporary directory and never printed), serves
# the dashboard with its own Vite dev server (127.0.0.1:$E2E_UI_PORT, default 5199) and runs the
# Playwright journey, which signs in through Dex like an analyst would.
#
# Isolation from anything already running (for example your own `npm run dev`):
# - both ports must be free, or the script stops before starting anything;
# - Vite uses a private cache directory (RISKLENS_VITE_CACHE_DIR), so it shares no lock or
#   dependency cache with another dev server of this project;
# - logs, Playwright output and screenshots go to a temporary directory, not the project;
# - containers have per-run names; cleanup stops only this run's Vite process and containers and
#   deletes only the generated merchants' rows, memberships and this run's sessions. The development
#   database is not touched.
#
# Needs: `docker compose up -d --wait db api` (built image risklens-api), the risklens_test database
# (migrated to 011 by this script), the Dex image (ghcr.io/dexidp/dex:v2.46.1, pulled on first run),
# and `cd dashboard && npm ci && npx playwright install chromium`.
set -u
cd "$(dirname "$0")/.."
API_PORT="${E2E_API_PORT:-8001}"
UI_PORT="${E2E_UI_PORT:-5199}"
DEX_PORT="${E2E_DEX_PORT:-5557}"
for port in "$API_PORT" "$UI_PORT" "$DEX_PORT"; do
  # In use if something accepts connections there (a bind test also fails on lingering closed sockets).
  if python3 -c "import socket, sys; socket.create_connection(('127.0.0.1', int(sys.argv[1])), timeout=1).close()" "$port" 2>/dev/null; then
    echo "Port $port on 127.0.0.1 is in use; set E2E_API_PORT / E2E_UI_PORT / E2E_DEX_PORT to free ports." >&2
    exit 2
  fi
done
STATE=$(mktemp -d "${TMPDIR:-/tmp}/risklens-e2e.XXXXXX")
NET=$(docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}}{{end}}' $(docker compose ps -q db))
TEST_URL="$(docker compose exec -T api python -c "import os; from psycopg.conninfo import make_conninfo; print(make_conninfo(os.environ['DATABASE_URL'], dbname='risklens_test'))")"
SUFFIX=$(python3 -c "import secrets; print(secrets.token_hex(4))")
MA="e2e-a-$SUFFIX"; MB="e2e-b-$SUFFIX"
API_NAME="risklens-e2e-api-$SUFFIX"; WORKER_NAME="risklens-e2e-worker-$SUFFIX"; DEX_NAME="risklens-e2e-dex-$SUFFIX"
ISSUER="http://127.0.0.1:$DEX_PORT/dex"
KA=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))"); KB=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")
KEYS="{\"$MA\":\"$KA\",\"$MB\":\"$KB\"}"
cleanup() {
  # Only this run's Vite process (started directly, so $VITE_PID is Vite itself) and containers.
  if [ -n "${VITE_PID:-}" ]; then kill "$VITE_PID" 2>/dev/null; wait "$VITE_PID" 2>/dev/null; fi
  docker rm -f "$API_NAME" "$WORKER_NAME" "$DEX_NAME" >/dev/null 2>&1
  rm -rf "$STATE/vite-cache"
  docker run --rm --network "$NET" -e DATABASE_URL="$TEST_URL" risklens-api python -c "
import os, psycopg
with psycopg.connect(os.environ['DATABASE_URL'], autocommit=True) as c:
    m = ['$MA', '$MB']
    jobs = [str(r[0]) for r in c.execute('SELECT id FROM investigation_jobs WHERE merchant_id = ANY(%s)', (m,))]
    for t in ('checkpoint_writes', 'checkpoint_blobs', 'checkpoints'):
        if c.execute('SELECT to_regclass(%s)', (t,)).fetchone()[0]:
            c.execute(f'DELETE FROM {t} WHERE thread_id = ANY(%s)', (jobs,))
    c.execute('DELETE FROM provider_calls WHERE job_id::text = ANY(%s)', (jobs,))
    for t in ('investigation_jobs', 'review_cases', 'consumer_processed_events', 'outbox_events', 'audit_records',
              'transactions', 'analyst_memberships', 'analyst_membership_events'):
        c.execute(f'DELETE FROM {t} WHERE merchant_id = ANY(%s)', (m,))
    c.execute('DELETE FROM analyst_sessions WHERE issuer = %s', ('$ISSUER',))
print('e2e data removed')"
  echo "Logs, Playwright output and screenshots: $STATE"
}
trap cleanup EXIT
docker run --rm --network "$NET" -e DATABASE_URL="$TEST_URL" -e MERCHANT_API_KEYS="$KEYS" risklens-api python -m app.database
# Per-run identity provider: generated client secret and analysts, memberships granted in the test database.
mkdir -m 700 "$STATE/auth"
docker run --rm --network "$NET" -v "$PWD":/app -v "$STATE/auth":/auth -e DATABASE_URL="$TEST_URL" -e MERCHANT_API_KEYS="$KEYS" \
  risklens-api python scripts/setup_auth.py --out-dir /auth --issuer "$ISSUER" --internal-url "http://$DEX_NAME:5556/dex" \
  --merchants "$MA,$MB" --redirect "http://127.0.0.1:$UI_PORT/api/auth/callback" || exit 1
docker run -d --name "$DEX_NAME" --network "$NET" -p "127.0.0.1:$DEX_PORT:5556" -v "$STATE/auth/config.yaml":/etc/dex/config.yaml:ro \
  ghcr.io/dexidp/dex:v2.46.1 dex serve /etc/dex/config.yaml >/dev/null || exit 1
for i in $(seq 1 30); do curl -sf "$ISSUER/.well-known/openid-configuration" >/dev/null && break; sleep 1; done
docker run -d --name "$API_NAME" --network "$NET" -p "127.0.0.1:$API_PORT:8000" -e DATABASE_URL="$TEST_URL" -e MERCHANT_API_KEYS="$KEYS" \
  --env-file "$STATE/auth/env" risklens-api >/dev/null || exit 1
for i in $(seq 1 30); do curl -sf "http://127.0.0.1:$API_PORT/health/ready" >/dev/null && break; sleep 1; done
docker run --rm --network "$NET" -e DEMO_API_KEY="$KA" risklens-api python -m scripts.seed_dashboard_demo --base-url "http://$API_NAME:8000" --prefix e2ea
docker run --rm --network "$NET" -e DEMO_API_KEY="$KB" risklens-api python -m scripts.seed_dashboard_demo --base-url "http://$API_NAME:8000" --prefix e2eb --accounts 1
docker run --rm --network "$NET" -e DATABASE_URL="$TEST_URL" -e MERCHANT_API_KEYS="$KEYS" risklens-api python -m streaming.cases --reconcile
# One real PROVIDER_DISABLED failure: request an investigation, then run one pass of a disabled worker.
CASE1=$(curl -sf -H "X-API-Key: $KA" "http://127.0.0.1:$API_PORT/v1/cases?decision=review&sort=created_asc&limit=1" | python3 -c "import sys, json; print(json.load(sys.stdin)[0]['case_id'])")
curl -sf -X POST -H "X-API-Key: $KA" "http://127.0.0.1:$API_PORT/v1/cases/$CASE1/investigations" >/dev/null
docker run --rm --network "$NET" -e DATABASE_URL="$TEST_URL" -e INVESTIGATION_PROVIDER=disabled -e LANGSMITH_TRACING=false risklens-api python -c "
from investigation.settings import InvestigationSettings; from investigation.worker import Worker
w = Worker(InvestigationSettings()); print('disabled worker pass:', w.run_once()); w.close()"
docker run -d --name "$WORKER_NAME" --network "$NET" -e DATABASE_URL="$TEST_URL" -e INVESTIGATION_PROVIDER=fake -e INVESTIGATION_POLL_SECONDS=0.5 -e LANGSMITH_TRACING=false risklens-api python -m investigation.worker >/dev/null
cd dashboard
RISKLENS_API_URL="http://127.0.0.1:$API_PORT" RISKLENS_VITE_CACHE_DIR="$STATE/vite-cache" \
  ./node_modules/.bin/vite --host 127.0.0.1 --port "$UI_PORT" --strictPort --logLevel warn > "$STATE/vite.log" 2>&1 &
VITE_PID=$!
for i in $(seq 1 30); do
  kill -0 "$VITE_PID" 2>/dev/null || { echo "Vite did not start:" >&2; cat "$STATE/vite.log" >&2; exit 1; }
  curl -sf "http://127.0.0.1:$UI_PORT/" >/dev/null && break
  sleep 1
done
E2E_KEY_A="$KA" E2E_KEY_B="$KB" E2E_ANALYSTS_FILE="$STATE/auth/analysts.txt" E2E_API_URL="http://127.0.0.1:$API_PORT" E2E_BASE_URL="http://127.0.0.1:$UI_PORT" \
  E2E_SHOTS_DIR="$STATE/screenshots" npx playwright test --output "$STATE/test-results"
STATUS=$?
echo "playwright exit=$STATUS"
exit $STATUS

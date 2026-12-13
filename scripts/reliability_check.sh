#!/bin/sh
# Bounded reliability check on an isolated, disposable stack (Phase 7). See docs/OPERATIONS.md.
#
# Starts its own PostgreSQL, Redis and Kafka plus the API, outbox publisher, case consumer, feature
# worker and a *fake* investigation worker (no paid calls), all in per-run containers on a per-run
# network. Nothing of the development stack (or any other project) is used, stopped or modified.
# Synthetic traffic only; generated merchant keys are never printed.
#
# Phases (each bounded; the driver is scripts/reliability_load.py):
#   baseline        steady load with duplicate retries
#   kafka-outage    load while Kafka is paused for $OUTAGE_SECONDS, then drain
#   restarts        load while the publisher, case consumer and feature worker are restarted, then drain
#   postgres-outage load while PostgreSQL is paused for 5 s, then drain
#   redis-outage    load while Redis is paused for $OUTAGE_SECONDS (feature worker only), then drain
#   feedback        concurrent duplicate dispositions; feedback topic checked for one event per change
#   jobs            duplicate investigation requests; the fake worker is restarted mid-way
#   verify          invariants over everything above
#
# Limits (environment): SECONDS_PER_PHASE (default 30, max 120), CONCURRENCY (8, max 32),
# RATE (80 requests/s, max 500), OUTAGE_SECONDS (10). Resource guard: before every phase the run
# stops if the host 1-minute load average exceeds MAX_LOAD (default: number of host CPUs) or Docker
# memory in use (all containers, any project) exceeds MAX_MEM_PCT (default 85) percent of the Docker VM.
# This stack's own containers have memory limits (about 3.3 GiB in total at most). Results: a temporary directory (printed).
#
# MODE=sustained (Phase 7, spec item 3; scripts/sustained_load.py) runs, instead of the phases above, one open-loop
# sustained run on the same disposable stack with the HTTP rate limiter ON (default 1,200 requests per 60 s per
# merchant) and 4 merchants: warm-up, steady state, a pause of the case consumer while traffic continues, recovery,
# drain, then reconciliation (verify, verify-jobs). Workload: RATE_PER_MERCHANT (12 requests/s), WARMUP_SECONDS (15),
# STEADY_SECONDS (60), PAUSE_SECONDS (15), RECOVERY_SECONDS (45). STEADY_SECONDS above 120 needs
# SUSTAINED_APPROVED_HOST=1: run long measurements only on a dedicated or approved host, never the shared Docker VM.
# RELIABILITY_IMAGE selects the API image (default risklens-api); build an isolated one from the working tree with
#   docker build -t risklens-rel/api:local .
set -u
cd "$(dirname "$0")/.."
SECONDS_PER_PHASE="${SECONDS_PER_PHASE:-30}"; CONCURRENCY="${CONCURRENCY:-8}"; RATE="${RATE:-80}"
OUTAGE_SECONDS="${OUTAGE_SECONDS:-10}"
MODE="${MODE:-reliability}"; IMAGE="${RELIABILITY_IMAGE:-risklens-api}"
RATE_PER_MERCHANT="${RATE_PER_MERCHANT:-12}"; WARMUP_SECONDS="${WARMUP_SECONDS:-15}"; STEADY_SECONDS="${STEADY_SECONDS:-60}"
PAUSE_SECONDS="${PAUSE_SECONDS:-15}"; RECOVERY_SECONDS="${RECOVERY_SECONDS:-45}"
if [ "$MODE" = sustained ] && [ "$STEADY_SECONDS" -gt 120 ] && [ "${SUSTAINED_APPROVED_HOST:-0}" != 1 ]; then
  echo "STEADY_SECONDS=$STEADY_SECONDS needs SUSTAINED_APPROVED_HOST=1 (a dedicated or approved host);" \
       "on the shared Docker VM run only the smoke test (STEADY_SECONDS <= 120)." >&2; exit 2
fi
MAX_LOAD="${MAX_LOAD:-$(sysctl -n hw.ncpu 2>/dev/null || nproc)}"; MAX_MEM_PCT="${MAX_MEM_PCT:-85}"
[ "$SECONDS_PER_PHASE" -le 120 ] && [ "$CONCURRENCY" -le 32 ] || { echo "Limits: SECONDS_PER_PHASE<=120, CONCURRENCY<=32" >&2; exit 2; }
docker image inspect "$IMAGE" >/dev/null 2>&1 || { echo "Build the API image first: docker build -t $IMAGE ." >&2; exit 2; }

SUFFIX=$(python3 -c "import secrets; print(secrets.token_hex(4))")
P="risklens-rel-$SUFFIX"; NET="$P-net"
OUT=$(mktemp -d "${TMPDIR:-/tmp}/risklens-reliability.XXXXXX")
PGPASS=$(python3 -c "import secrets; print(secrets.token_urlsafe(18))")
MERCHANT_COUNT=2; [ "$MODE" = sustained ] && MERCHANT_COUNT=4
KEYS=$(python3 -c "import json, secrets, sys; print(json.dumps({f'rel-{chr(97 + i)}': secrets.token_urlsafe(24) for i in range(int(sys.argv[1]))}, separators=(',', ':')))" "$MERCHANT_COUNT")
DBURL="postgresql://risklens:$PGPASS@$P-pg:5432/risklens"
EVENTS="$OUT/events.log"
log() { echo "$(date -u +%H:%M:%S) $*" | tee -a "$EVENTS"; }

cleanup() {
  for c in api publisher cases features worker; do
    docker logs "$P-$c" > "$OUT/log-$c.txt" 2>&1  # full service logs (synthetic data; no keys are logged)
  done
  if [ "${KEEP_STACK:-0}" = 1 ]; then
    log "KEEP_STACK=1: stack left running for inspection. Remove with:"
    log "  docker rm -f -v $P-pg $P-redis $P-kafka $P-api $P-publisher $P-cases $P-features $P-worker; docker network rm $NET"
    return
  fi
  for c in pg redis kafka api publisher cases features worker; do docker rm -f -v "$P-$c" >/dev/null 2>&1; done
  docker network rm "$NET" >/dev/null 2>&1
  log "isolated stack removed; results in $OUT"
}
trap cleanup EXIT INT TERM

guard() {
  load=$(sysctl -n vm.loadavg 2>/dev/null | awk '{print $2}' || awk '{print $1}' /proc/loadavg)
  # Memory used by all containers over the Docker VM's total (MemPerc is per container limit, not additive).
  mem=$(docker stats --no-stream --format '{{.MemUsage}}' | python3 -c "
import re, subprocess, sys
units = {'B': 1, 'KiB': 2**10, 'MiB': 2**20, 'GiB': 2**30, 'kB': 1e3, 'MB': 1e6, 'GB': 1e9}
used = sum(float(m.group(1)) * units[m.group(2)] for line in sys.stdin
           if (m := re.match(r'\s*([\d.]+)\s*([A-Za-z]+)', line.split('/')[0])))
total = int(subprocess.run(['docker', 'info', '--format', '{{.MemTotal}}'], capture_output=True, text=True).stdout)
print(int(100 * used / total))")
  log "guard: load1=$load (max $MAX_LOAD) docker_mem=${mem}% (max $MAX_MEM_PCT%)"
  if awk -v l="$load" -v m="$MAX_LOAD" 'BEGIN {exit !(l > m)}' || [ "$mem" -gt "$MAX_MEM_PCT" ]; then
    log "STOP: resource limit exceeded before phase $1"; exit 3
  fi
}

# RATE_LIMIT_REQUESTS=0: this check drives up to RATE requests/s through two merchants on purpose, so the
# per-merchant API rate limit (default 1,200 per 60 s) is switched off for its isolated API.
# The sustained mode keeps the API's default rate limit (1,200 per 60 s per merchant) so unexpected 429s are visible.
LIMITER="-e RATE_LIMIT_REQUESTS=0"; [ "$MODE" = sustained ] && LIMITER=""
COMMON="--network $NET -e DATABASE_URL=$DBURL -e MERCHANT_API_KEYS=$KEYS -e KAFKA_BOOTSTRAP_SERVERS=$P-kafka:9092 \
  -e REDIS_URL=redis://$P-redis:6379/0 -e KAFKA_TOPIC_PARTITIONS=6 -e LANGSMITH_TRACING=false $LIMITER"
service() {  # name, then the command
  name=$1; shift
  docker run -d --name "$P-$name" $COMMON --memory 384m --restart unless-stopped "$IMAGE" "$@" >/dev/null
}
driver() {
  docker run --rm $COMMON -e RELIABILITY_API_URL="http://$P-api:8000" -v "$PWD/scripts":/app/scripts:ro \
    -v "$OUT":/out "$IMAGE" python -m scripts.reliability_load --out /out "$@"
}
load_phase() {  # label, then optional background fault command run after 10 s
  label=$1; shift
  guard "$label"
  log "phase $label: ${SECONDS_PER_PHASE}s, concurrency $CONCURRENCY, rate <= $RATE/s"
  driver load --label "$label" --seconds "$SECONDS_PER_PHASE" --concurrency "$CONCURRENCY" --rate "$RATE" &
  DRIVER=$!
  if [ $# -gt 0 ]; then sleep 10; "$@"; fi
  wait $DRIVER
  driver drain --label "$label" --timeout 120 || { log "phase $label: did not drain within 120 s"; UNDRAINED="$UNDRAINED $label"; }
}
pause_for() {  # container, seconds
  log "fault: pause $1 for $2 s"; docker pause "$P-$1" >/dev/null; sleep "$2"; docker unpause "$P-$1" >/dev/null
  log "fault: unpaused $1"
}
restart_streaming() {
  for c in publisher cases features; do log "fault: restart $c"; docker restart -t 5 "$P-$c" >/dev/null; sleep 3; done
}

log "run $SUFFIX: results in $OUT"
docker network create "$NET" >/dev/null || exit 1
docker run -d --name "$P-pg" --network "$NET" --memory 512m -e POSTGRES_USER=risklens -e POSTGRES_PASSWORD="$PGPASS" \
  -e POSTGRES_DB=risklens risklens-postgres:16-pgvector >/dev/null || exit 1
docker run -d --name "$P-redis" --network "$NET" --memory 128m redis:8.2.3 redis-server --save "" --appendonly no >/dev/null || exit 1
docker run -d --name "$P-kafka" --network "$NET" --memory 768m -e KAFKA_HEAP_OPTS="-Xms256m -Xmx512m" -e KAFKA_NODE_ID=1 -e KAFKA_PROCESS_ROLES=broker,controller \
  -e KAFKA_LISTENERS=PLAINTEXT://:9092,CONTROLLER://:9093 -e KAFKA_ADVERTISED_LISTENERS=PLAINTEXT://$P-kafka:9092 \
  -e KAFKA_CONTROLLER_LISTENER_NAMES=CONTROLLER -e KAFKA_LISTENER_SECURITY_PROTOCOL_MAP=CONTROLLER:PLAINTEXT,PLAINTEXT:PLAINTEXT \
  -e KAFKA_CONTROLLER_QUORUM_VOTERS=1@localhost:9093 -e KAFKA_OFFSETS_TOPIC_REPLICATION_FACTOR=1 \
  -e KAFKA_TRANSACTION_STATE_LOG_REPLICATION_FACTOR=1 -e KAFKA_TRANSACTION_STATE_LOG_MIN_ISR=1 \
  -e KAFKA_GROUP_INITIAL_REBALANCE_DELAY_MS=0 -e KAFKA_AUTO_CREATE_TOPICS_ENABLE=false apache/kafka:4.1.1 >/dev/null || exit 1
# Readiness conditions, not fixed sleeps (bounded to 3 minutes).
for i in $(seq 1 90); do
  docker exec "$P-pg" pg_isready -U risklens -d risklens >/dev/null 2>&1 && docker exec "$P-redis" redis-cli ping >/dev/null 2>&1 \
    && docker exec "$P-kafka" /opt/kafka/bin/kafka-broker-api-versions.sh --bootstrap-server localhost:9092 >/dev/null 2>&1 && break
  [ "$i" -eq 90 ] && { log "dependencies not ready in 180 s"; exit 1; }
  sleep 2
done
log "dependencies ready"
docker run --rm $COMMON "$IMAGE" python -m app.database >/dev/null || exit 1
service api uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000
service publisher python -m streaming.publisher
service cases python -m streaming.cases
service features python -m streaming.features
docker run -d --name "$P-worker" $COMMON --memory 384m -e INVESTIGATION_PROVIDER=fake -e INVESTIGATION_POLL_SECONDS=0.5 \
  --restart unless-stopped "$IMAGE" python -m investigation.worker >/dev/null
for i in $(seq 1 60); do
  docker exec "$P-api" python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health/ready', timeout=2)" \
    >/dev/null 2>&1 && break
  [ "$i" -eq 60 ] && { log "API not ready in 60 s"; exit 1; }
  sleep 1
done
log "stack ready"

if [ "$MODE" = sustained ]; then
  FAILED=""
  sdriver() {  # bounded: the driver is stopped with SIGINT after $1 seconds
    limit=$1; shift
    docker run --rm $COMMON -e RELIABILITY_API_URL="http://$P-api:8000" -v "$PWD/scripts":/app/scripts:ro \
      -v "$OUT":/out "$IMAGE" timeout -s INT "$limit" python -m scripts.sustained_load --out /out "$@"
  }
  diagnostics() {  # $1 = reason; snapshot of the stack for a timed-out or failed run
    {
      echo "== $1 at $(date -u +%H:%M:%S)"; docker ps -a --filter "name=$P-" --format '{{.Names}} {{.Status}}'
      docker stats --no-stream --format '{{.Name}} {{.CPUPerc}} {{.MemUsage}}' $(docker ps -q --filter "name=$P-")
      docker exec "$P-pg" psql -U risklens -d risklens -At -c "SELECT 'unpublished', count(*) FROM outbox_events WHERE published_at IS NULL
        UNION ALL SELECT 'jobs_unfinished', count(*) FROM investigation_jobs WHERE status IN ('queued','running')
        UNION ALL SELECT 'dead_letters', count(*) FROM consumer_dead_letters"
    } >> "$OUT/diagnostics.txt" 2>&1
    log "diagnostics captured ($1): $OUT/diagnostics.txt"
  }
  TOTAL=$(python3 -c "print(int($WARMUP_SECONDS + $STEADY_SECONDS + $PAUSE_SECONDS + $RECOVERY_SECONDS))")
  LIMIT=$((TOTAL + 180 + 120))  # traffic + drain timeout + analysis margin
  guard sustained
  log "host: $(sysctl -n machdep.cpu.brand_string 2>/dev/null || uname -m), $(sysctl -n hw.ncpu 2>/dev/null) CPUs; Docker VM $(docker info --format '{{.NCPU}} CPUs, {{.MemTotal}} bytes'); image $IMAGE"
  log "workload: $MERCHANT_COUNT merchants x $RATE_PER_MERCHANT requests/s (offered $(python3 -c "print($MERCHANT_COUNT * $RATE_PER_MERCHANT)") requests/s), mix 84% new transactions / 5% retries / 10% reads / 1% investigation requests; warm-up ${WARMUP_SECONDS}s, steady ${STEADY_SECONDS}s, case consumer paused ${PAUSE_SECONDS}s, recovery ${RECOVERY_SECONDS}s; rate limiter on (1,200/60 s per merchant), rules-only scoring, pool 5, one uvicorn worker, fake investigation worker; driver bounded at ${LIMIT}s"
  sdriver "$LIMIT" sustained --rate-per-merchant "$RATE_PER_MERCHANT" --warmup "$WARMUP_SECONDS" --steady "$STEADY_SECONDS" \
    --pause "$PAUSE_SECONDS" --recovery "$RECOVERY_SECONDS" > "$OUT/sustained-driver.log" 2>&1 &
  DRIVER=$!
  for i in $(seq 1 120); do [ -f "$OUT/sustained-start.json" ] && break; sleep 0.5; done
  [ -f "$OUT/sustained-start.json" ] || { log "driver did not start"; diagnostics "driver did not start"; exit 1; }
  START=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['start_epoch'])" "$OUT/sustained-start.json")
  # Resource snapshot in the middle of the steady state (host details for the report).
  python3 -c "import time,sys; time.sleep(max(0, float(sys.argv[1]) + float(sys.argv[2]) / 2 - time.time()))" "$(python3 -c "print($START + $WARMUP_SECONDS)")" "$STEADY_SECONDS"
  docker stats --no-stream --format '{{.Name}} {{.CPUPerc}} {{.MemUsage}}' $(docker ps -q --filter "name=$P-") > "$OUT/stats-steady.txt" 2>&1
  log "steady-state resource snapshot: $(tr '\n' ';' < "$OUT/stats-steady.txt")"
  python3 -c "import time,sys; time.sleep(max(0, float(sys.argv[1]) - time.time()))" "$(python3 -c "print($START + $WARMUP_SECONDS + $STEADY_SECONDS)")"
  PSTART=$(python3 -c 'import time; print(time.time())')
  log "fault: pause case consumer for ${PAUSE_SECONDS}s (traffic continues)"; docker pause "$P-cases" >/dev/null
  sleep "$PAUSE_SECONDS"; docker unpause "$P-cases" >/dev/null
  PEND=$(python3 -c 'import time; print(time.time())')
  log "fault: case consumer resumed"
  printf '{"pause_start": %s, "pause_end": %s, "container": "cases"}\n' "$PSTART" "$PEND" > "$OUT/pause.json"
  wait $DRIVER; rc=$?
  tail -1 "$OUT/sustained-driver.log" | cut -c1-600 | tee -a "$EVENTS"
  case $rc in
    0) log "sustained: all pass criteria met" ;;
    124|130) log "TIMEOUT: driver stopped after ${LIMIT}s"; diagnostics timeout; FAILED="$FAILED sustained-timeout" ;;
    *) log "sustained: pass criteria NOT all met (driver exit $rc)"; diagnostics "criteria not met"; FAILED="$FAILED sustained-criteria" ;;
  esac
  log "phase verify"; driver verify; STATUS=$?
  sdriver 300 verify-jobs; JSTATUS=$?
  [ $JSTATUS -ne 0 ] && FAILED="$FAILED verify-jobs"
  [ -n "$FAILED" ] && { log "FAILED:$FAILED"; [ $STATUS -eq 0 ] && STATUS=1; }
  for c in api publisher cases features worker; do
    echo "== $c: restarts=$(docker inspect -f '{{.RestartCount}}' "$P-$c") warnings/errors (last 20) ==" >> "$OUT/service-logs.txt"
    docker logs "$P-$c" 2>&1 | grep -E "WARNING|ERROR|Traceback" | tail -20 >> "$OUT/service-logs.txt"
  done
  log "sustained run exit=$STATUS"
  exit $STATUS
fi

PHASES="${PHASES:-baseline kafka-outage restarts postgres-outage redis-outage feedback jobs}"
FAILED=""; UNDRAINED=""
for phase in $PHASES; do
  case $phase in
    baseline) load_phase baseline ;;
    kafka-outage) load_phase kafka-outage pause_for kafka "$OUTAGE_SECONDS" ;;
    restarts) load_phase restarts restart_streaming ;;
    postgres-outage) load_phase postgres-outage pause_for pg 5 ;;
    redis-outage) load_phase redis-outage pause_for redis "$OUTAGE_SECONDS" ;;
    feedback) guard feedback; log "phase feedback"; driver feedback --cases 20 || FAILED="$FAILED feedback" ;;
    jobs)
      guard jobs; log "phase jobs (fake worker restarted after 2 s)"
      driver jobs --cases 10 &
      JOBS=$!
      sleep 2; log "fault: restart worker"; docker restart -t 5 "$P-worker" >/dev/null
      wait $JOBS || FAILED="$FAILED jobs" ;;
    *) log "unknown phase $phase"; exit 2 ;;
  esac
done
log "phase verify"; driver verify; STATUS=$?
[ -n "$FAILED$UNDRAINED" ] && { log "FAILED:$FAILED; not drained:$UNDRAINED"; [ $STATUS -eq 0 ] && STATUS=1; }
for c in api publisher cases features worker; do
  echo "== $c: restarts=$(docker inspect -f '{{.RestartCount}}' "$P-$c") warnings/errors (last 20) ==" >> "$OUT/service-logs.txt"
  docker logs "$P-$c" 2>&1 | grep -E "WARNING|ERROR|Traceback" | tail -20 >> "$OUT/service-logs.txt"
done
log "verify exit=$STATUS"
exit $STATUS

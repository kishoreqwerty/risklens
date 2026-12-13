#!/bin/sh
# Backup/restore recovery drill (Phase 7), on a disposable stack. See docs/OPERATIONS.md, "Backup and restore".
#
# Creates its own source PostgreSQL server, a separate destination server and an API container, all in
# per-run containers on a per-run network (risklens-drill-<id>-*). Nothing of the development stack, the
# real live ledger or any other project is used, stopped or modified. Synthetic data and the fake provider.
#
#   1. seed the source: transactions, a review case, a completed fake-provider investigation and an analyst
#      disposition with its audit record; record IDs and expected values (scripts/recovery_drill.py)
#   2. pg_dump -Fc the application database; restore with pg_restore --exit-on-error --single-transaction into a
#      fresh, empty database on the destination server (a non-empty destination is refused; a truncated dump must
#      fail and leave its target empty)
#   3. compare table fingerprints (row count + md5 of every row) between source and restored database
#   4. start an API on the restored database; verify readiness, the case, attribution, the investigation result,
#      the audit record and merchant isolation over HTTP
#   5. ledger: a disposable ledger database (historical carry-over + one settled call) is dumped, restored into
#      another fresh database and compared (totals, rows, settlement); its protections must still refuse writes
#
# Results and dumps go to a private temporary directory (printed; mode 700). Dumps are deleted at the end
# unless KEEP_DUMPS=1. Exit 0 only if every check passed. Resource guard as in scripts/reliability_check.sh.
set -u
cd "$(dirname "$0")/.."
REPO=$(pwd)
MAX_LOAD="${MAX_LOAD:-$(sysctl -n hw.ncpu 2>/dev/null || nproc)}"; MAX_MEM_PCT="${MAX_MEM_PCT:-85}"
# Images (override to drill freshly built ones, e.g. the risklens-scan/* tags from scripts/image_scan.sh).
API_IMAGE="${DRILL_API_IMAGE:-risklens-api}"; PG_IMAGE="${DRILL_PG_IMAGE:-risklens-postgres:16-pgvector}"
docker image inspect "$API_IMAGE" >/dev/null 2>&1 || { echo "Build the API image first: docker compose build api" >&2; exit 2; }
docker image inspect "$PG_IMAGE" >/dev/null 2>&1 || { echo "Build the database image first: docker compose build db" >&2; exit 2; }

SUFFIX=$(python3 -c "import secrets; print(secrets.token_hex(4))")
P="risklens-drill-$SUFFIX"; NET="$P-net"
OUT=$(mktemp -d "${TMPDIR:-/tmp}/risklens-recovery.XXXXXX"); chmod 700 "$OUT"
PGPASS=$(python3 -c "import secrets; print(secrets.token_urlsafe(18))")
KEYS=$(python3 -c "import json, secrets; print(json.dumps({'drill-a': secrets.token_urlsafe(24), 'drill-b': secrets.token_urlsafe(24)}, separators=(',', ':')))")
SRC_URL="postgresql://risklens:$PGPASS@$P-src:5432/risklens"
DST_URL="postgresql://risklens:$PGPASS@$P-dst:5432/risklens_restored"
FAILED=""
log() { echo "$(date -u +%H:%M:%S) $*" | tee -a "$OUT/events.log"; }
now() { python3 -c 'import time; print(f"{time.time():.3f}")'; }
elapsed() { python3 -c "import sys; print(f'{float(sys.argv[2]) - float(sys.argv[1]):.2f}')" "$1" "$2"; }

cleanup() {
  for c in api src dst; do docker logs "$P-$c" > "$OUT/log-$c.txt" 2>&1; done
  if [ "${KEEP_DUMPS:-0}" != 1 ]; then rm -f "$OUT"/*.dump; fi
  for c in api src dst; do docker rm -f -v "$P-$c" >/dev/null 2>&1; done
  docker network rm "$NET" >/dev/null 2>&1
  log "disposable stack removed; results in $OUT"
}
trap cleanup EXIT INT TERM

guard() {
  load=$(sysctl -n vm.loadavg 2>/dev/null | awk '{print $2}' || awk '{print $1}' /proc/loadavg)
  mem=$(docker stats --no-stream --format '{{.MemUsage}}' | python3 -c "
import re, subprocess, sys
units = {'B': 1, 'KiB': 2**10, 'MiB': 2**20, 'GiB': 2**30, 'kB': 1e3, 'MB': 1e6, 'GB': 1e9}
used = sum(float(m.group(1)) * units[m.group(2)] for line in sys.stdin
           if (m := re.match(r'\s*([\d.]+)\s*([A-Za-z]+)', line.split('/')[0])))
total = int(subprocess.run(['docker', 'info', '--format', '{{.MemTotal}}'], capture_output=True, text=True).stdout)
print(int(100 * used / total))")
  log "guard: load1=$load (max $MAX_LOAD) docker_mem=${mem}% (max $MAX_MEM_PCT%)"
  if awk -v l="$load" -v m="$MAX_LOAD" 'BEGIN {exit !(l > m)}' || [ "$mem" -gt "$MAX_MEM_PCT" ]; then
    log "STOP: resource limit exceeded before $1"; exit 3
  fi
}
driver() {  # subcommand, then extra docker env flags
  cmd=$1; shift
  docker run --rm --network "$NET" -e MERCHANT_API_KEYS="$KEYS" -e INVESTIGATION_PROVIDER=fake -e LANGSMITH_TRACING=false \
    -e PYTHONDONTWRITEBYTECODE=1 "$@" -v "$REPO":/app:ro -v "$OUT":/out "$API_IMAGE" \
    python -m scripts.recovery_drill "$cmd" --out /out
}
user_relations() {  # container, database -> number of tables/views/sequences outside system schemas
  docker exec "$1" psql -U risklens -d "$2" -At -c "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg_toast%' AND c.relkind IN ('r','v','m','S','p','f')"
}
restore_into() {  # container, database, dump file -> 0 restored, 4 refused (not empty), other = pg_restore failed
  existing=$(user_relations "$1" "$2")
  if [ "$existing" != 0 ]; then
    log "REFUSED: $2 on $1 is not empty ($existing relations); restore only into a fresh, empty database"
    return 4
  fi
  docker exec -i "$1" pg_restore -U risklens -d "$2" --exit-on-error --single-transaction --no-owner < "$3"
}
fingerprint() {  # container, database -> one line per table: name|rows|md5 of all rows
  for t in transactions audit_records outbox_events review_cases investigation_jobs provider_calls analyst_memberships \
           analyst_membership_events analyst_sessions schema_migrations rag_documents rag_chunks rag_embeddings api_rate_limits; do
    docker exec "$1" psql -U risklens -d "$2" -At -c \
      "SELECT '$t', count(*), md5(coalesce(string_agg(x::text, '|' ORDER BY x::text), '')) FROM $t x"
  done
}
wait_pg() {
  for i in $(seq 1 90); do
    docker exec "$1" pg_isready -U risklens -h 127.0.0.1 >/dev/null 2>&1 && return 0
    sleep 2
  done
  log "$1 not ready in 180 s"; exit 1
}

log "run $SUFFIX: results in $OUT"
guard setup
docker network create "$NET" >/dev/null || exit 1
for c in src dst; do
  docker run -d --name "$P-$c" --network "$NET" --memory 512m -e POSTGRES_USER=risklens -e POSTGRES_PASSWORD="$PGPASS" \
    -e POSTGRES_DB=risklens "$PG_IMAGE" >/dev/null || exit 1
done
wait_pg "$P-src"; wait_pg "$P-dst"
log "source and destination servers ready ($PG_IMAGE, API $API_IMAGE; PostgreSQL $(docker exec "$P-src" psql -U risklens -At -c 'SHOW server_version'))"

# ---- 1. Seed the source and record expected values -----------------------------------------------------------
driver seed-app -e DATABASE_URL="$SRC_URL" > "$OUT/seed-app.log" 2>&1 || { tail -20 "$OUT/seed-app.log"; log "seed failed"; exit 1; }
log "seeded: $(tail -1 "$OUT/seed-app.log")"
fingerprint "$P-src" risklens > "$OUT/fingerprint-source.txt"

# ---- 2. Back up, then restore into a fresh database on the other server ---------------------------------------
t0=$(now)
docker exec "$P-src" pg_dump -U risklens -d risklens -Fc --no-owner > "$OUT/app.dump" || { log "pg_dump failed"; exit 1; }
t1=$(now)
APP_DUMP_BYTES=$(wc -c < "$OUT/app.dump" | tr -d ' ')
APP_DB_BYTES=$(docker exec "$P-src" psql -U risklens -d risklens -At -c "SELECT pg_database_size('risklens')")
APP_ENTRIES=$(docker exec -i "$P-dst" pg_restore --list < "$OUT/app.dump" | grep -vc '^;')
log "backup: app.dump $APP_DUMP_BYTES bytes ($APP_ENTRIES archive entries) from a $APP_DB_BYTES-byte database in $(elapsed "$t0" "$t1") s"
docker exec "$P-dst" createdb -U risklens risklens_restored || exit 1
t2=$(now)
restore_into "$P-dst" risklens_restored "$OUT/app.dump"; rc=$?
t3=$(now)
[ $rc -eq 0 ] || { log "restore FAILED (exit $rc)"; exit 1; }
APP_RESTORE_SECONDS=$(elapsed "$t2" "$t3")
log "restore: risklens_restored in $APP_RESTORE_SECONDS s"
restore_into "$P-dst" risklens_restored "$OUT/app.dump"; rc=$?
if [ $rc -eq 4 ]; then log "check: a second restore into the now non-empty database was refused (as required)"
else log "CHECK FAILED: restore into a non-empty database was not refused (exit $rc)"; FAILED="$FAILED nonempty_refusal"; fi

# A damaged archive must fail the restore, and --single-transaction must leave the target empty.
head -c $((APP_DUMP_BYTES / 2)) "$OUT/app.dump" > "$OUT/truncated.dump"
docker exec "$P-dst" createdb -U risklens risklens_damaged || exit 1
restore_into "$P-dst" risklens_damaged "$OUT/truncated.dump" > "$OUT/damaged-restore.log" 2>&1; rc=$?
left=$(user_relations "$P-dst" risklens_damaged)
if [ $rc -ne 0 ] && [ $rc -ne 4 ] && [ "$left" = 0 ]; then
  log "check: a truncated dump failed to restore (pg_restore exit $rc: $(grep -m1 -i error "$OUT/damaged-restore.log")) and left 0 relations"
else log "CHECK FAILED: truncated dump restore exit $rc, $left relations left"; FAILED="$FAILED damaged_restore"; fi

# ---- 3. Table fingerprints ------------------------------------------------------------------------------------
fingerprint "$P-dst" risklens_restored > "$OUT/fingerprint-restored.txt"
if cmp -s "$OUT/fingerprint-source.txt" "$OUT/fingerprint-restored.txt"; then
  log "check: $(wc -l < "$OUT/fingerprint-source.txt" | tr -d ' ') table fingerprints identical (rows: $(awk -F'|' '{s+=$2} END {print s}' "$OUT/fingerprint-source.txt"))"
else log "CHECK FAILED: table fingerprints differ"; diff "$OUT/fingerprint-source.txt" "$OUT/fingerprint-restored.txt" | tee -a "$OUT/events.log"; FAILED="$FAILED fingerprints"; fi

# ---- 4. API on the restored database --------------------------------------------------------------------------
docker run -d --name "$P-api" --network "$NET" --memory 384m -e DATABASE_URL="$DST_URL" -e MERCHANT_API_KEYS="$KEYS" \
  -e LANGSMITH_TRACING=false -e PYTHONDONTWRITEBYTECODE=1 -v "$REPO":/app:ro "$API_IMAGE" \
  uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000 >/dev/null || exit 1
t4=$(now)
for i in $(seq 1 60); do
  docker exec "$P-api" python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health/ready', timeout=2)" \
    >/dev/null 2>&1 && break
  [ "$i" -eq 60 ] && { log "API on the restored database not ready in 60 s"; exit 1; }
  sleep 1
done
log "API ready on the restored database after $(elapsed "$t4" "$(now)") s"
if driver verify-app -e DRILL_API_URL="http://$P-api:8000" > "$OUT/verify-app.log" 2>&1; then log "check: application $(tail -1 "$OUT/verify-app.log")"
else log "CHECK FAILED: application $(tail -1 "$OUT/verify-app.log")"; FAILED="$FAILED application"; fi

# ---- 5. Disposable ledger --------------------------------------------------------------------------------------
docker exec "$P-src" createdb -U risklens drill_ledger && docker exec "$P-src" createdb -U risklens drill_legacy || exit 1
driver seed-ledger -e DATABASE_URL="$SRC_URL" -e DRILL_LEDGER_URL="postgresql://risklens:$PGPASS@$P-src:5432/drill_ledger" \
  -e DRILL_LEGACY_URL="postgresql://risklens:$PGPASS@$P-src:5432/drill_legacy" > "$OUT/seed-ledger.log" 2>&1 \
  || { tail -20 "$OUT/seed-ledger.log"; log "ledger seed failed"; exit 1; }
t5=$(now)
docker exec "$P-src" pg_dump -U risklens -d drill_ledger -Fc --no-owner > "$OUT/ledger.dump" || { log "ledger pg_dump failed"; exit 1; }
t6=$(now)
LEDGER_DUMP_BYTES=$(wc -c < "$OUT/ledger.dump" | tr -d ' ')
log "backup: ledger.dump $LEDGER_DUMP_BYTES bytes in $(elapsed "$t5" "$t6") s"
docker exec "$P-dst" createdb -U risklens drill_ledger_restored || exit 1
t7=$(now)
restore_into "$P-dst" drill_ledger_restored "$OUT/ledger.dump"; rc=$?
t8=$(now)
[ $rc -eq 0 ] || { log "ledger restore FAILED (exit $rc)"; exit 1; }
LEDGER_RESTORE_SECONDS=$(elapsed "$t7" "$t8")
log "restore: drill_ledger_restored in $LEDGER_RESTORE_SECONDS s"
if driver verify-ledger -e DATABASE_URL="$DST_URL" -e DRILL_LEDGER_URL="postgresql://risklens:$PGPASS@$P-dst:5432/drill_ledger_restored" \
    > "$OUT/verify-ledger.log" 2>&1; then log "check: ledger $(tail -1 "$OUT/verify-ledger.log")"
else log "CHECK FAILED: ledger $(tail -1 "$OUT/verify-ledger.log")"; FAILED="$FAILED ledger"; fi

python3 - "$OUT" "$APP_DUMP_BYTES" "$APP_DB_BYTES" "$APP_ENTRIES" "$APP_RESTORE_SECONDS" "$LEDGER_DUMP_BYTES" "$LEDGER_RESTORE_SECONDS" "$FAILED" <<'EOF'
import json, sys
out, app_dump, app_db, entries, app_restore, ledger_dump, ledger_restore, failed = sys.argv[1:]
summary = {"application": {"dump_bytes": int(app_dump), "database_bytes": int(app_db), "archive_entries": int(entries),
                           "restore_seconds": float(app_restore)},
           "ledger": {"dump_bytes": int(ledger_dump), "restore_seconds": float(ledger_restore)},
           "failed": failed.split()}
open(f"{out}/summary.json", "w").write(json.dumps(summary, indent=2) + "\n")
EOF
if [ -n "$FAILED" ]; then log "DRILL FAILED:$FAILED"; exit 1; fi
log "DRILL PASSED"

#!/bin/sh
# Startup checks for a rebuilt db image on disposable volumes (Phase 7; docs/OPERATIONS.md, "Refreshing gosu").
#
#   ./scripts/db_image_check.sh <new-image> [previous-image] [platform]
#   ./scripts/db_image_check.sh risklens-scan/db:local                       # previous image: risklens-postgres:16-pgvector
#   ./scripts/db_image_check.sh risklens-scan/db:amd64 <amd64-previous> linux/amd64
#
# 1. fresh initialization by the stock entrypoint (pgvector available)
# 2. startup on data created by the previous image: rows and ordered checksum, collation version, amcheck
# 3. PID 1 and every PostgreSQL process run as uid 999 (postgres): the entrypoint's gosu privilege drop works
# 4. clean shutdown (exit 0) and restart without crash recovery
# Creates only risklens-dbtest-<id>-* containers and volumes, removed at the end. Exit 0 only if all checks pass.
set -u
NEW=$1; OLD=${2:-risklens-postgres:16-pgvector}; PLATFORM=${3:-}
ID=$(python3 -c "import secrets; print(secrets.token_hex(3))"); P="risklens-dbtest-$ID"
PW=$(python3 -c "import secrets; print(secrets.token_urlsafe(12))")
PLAT=${PLATFORM:+--platform $PLATFORM}
FAIL=0
ok() { echo "PASS $*"; }
bad() { echo "FAIL $*"; FAIL=1; }
cleanup() { docker rm -f "$P-pg" >/dev/null 2>&1; docker volume rm "$P-fresh" "$P-old" >/dev/null 2>&1; }
trap cleanup EXIT
start() {  # image volume [platform]
  docker rm -f "$P-pg" >/dev/null 2>&1
  docker run -d --name "$P-pg" $3 -v "$2":/var/lib/postgresql/data -e POSTGRES_USER=risklens -e POSTGRES_PASSWORD="$PW" \
    -e POSTGRES_DB=risklens "$1" >/dev/null || return 1
  for i in $(seq 1 120); do
    docker exec "$P-pg" pg_isready -U risklens -h 127.0.0.1 >/dev/null 2>&1 && docker exec "$P-pg" psql -U risklens -d risklens -Atc "SELECT 1" >/dev/null 2>&1 && return 0
    sleep 1
  done
  return 1
}
q() { docker exec "$P-pg" psql -U risklens -d risklens -At -c "$1"; }
users() {  # every postgres process and its uid; PID 1 must be postgres (privilege dropped by gosu)
  docker exec "$P-pg" sh -c 'for d in /proc/[0-9]*; do c=$(tr "\0" " " < $d/cmdline 2>/dev/null | cut -c1-40); [ -n "$c" ] && echo "$(basename $d) $(awk "/^Uid:/{print \$2}" $d/status) $c"; done' \
    | grep -E "postgres" | grep -v "sh -c"
}
check_users() {
  out=$(users); pid1=$(echo "$out" | awk '$1==1')
  nonpg=$(echo "$out" | awk '$2!=999' | grep -v "^$" || true)
  # Under emulation (Rosetta/QEMU) the command line is prefixed by the emulator; the uid is what matters.
  if echo "$pid1" | grep -qE "^1 999 .*postgres" && [ -z "$nonpg" ]; then ok "$1: PID 1 and all $(echo "$out" | wc -l | tr -d ' ') postgres processes run as uid 999 (postgres)"
  else bad "$1: process users: $out"; fi
}

echo "== image $NEW ${PLATFORM:-(native)}: $(docker run --rm $PLAT --entrypoint gosu "$NEW" --version)"
docker run --rm $PLAT --entrypoint sh "$NEW" -c 'id postgres; postgres --version; dpkg-query -W postgresql-16-pgvector; grep -c "exec gosu postgres" /usr/local/bin/docker-entrypoint.sh'

# 1. Fresh initialization
docker volume create "$P-fresh" >/dev/null
if start "$NEW" "$P-fresh" "$PLAT"; then
  ok "fresh: initialized and accepting connections ($(q 'SHOW server_version'))"
  q "CREATE EXTENSION vector" >/dev/null && ok "fresh: pgvector $(q "SELECT extversion FROM pg_extension WHERE extname='vector'")" || bad "fresh: pgvector"
  docker logs "$P-pg" 2>&1 | grep -q "PostgreSQL init process complete" && ok "fresh: stock entrypoint ran initdb" || bad "fresh: no init log"
  check_users fresh
else bad "fresh: did not start"; docker logs "$P-pg" 2>&1 | tail -5; fi

# 2. Data created by the previous image
docker volume create "$P-old" >/dev/null
start "$OLD" "$P-old" "$PLAT" || { bad "old image did not start"; exit 1; }
q "CREATE EXTENSION vector; CREATE EXTENSION amcheck; CREATE TABLE t (name text, v vector(3)); CREATE INDEX t_name ON t (name);
   INSERT INTO t SELECT 'n' || g || chr(192 + g % 50), '[1,2,3]' FROM generate_series(1, 5000) g;" >/dev/null
before=$(q "SELECT count(*), md5(string_agg(name, ',' ORDER BY name)) FROM t")
docker stop -t 30 "$P-pg" >/dev/null
if start "$NEW" "$P-old" "$PLAT"; then
  after=$(q "SELECT count(*), md5(string_agg(name, ',' ORDER BY name)) FROM t")
  [ "$before" = "$after" ] && ok "previous-image data: rows and ordered checksum identical ($after)" || bad "data differs: $before vs $after"
  cv=$(q "SELECT datcollversion || '/' || pg_database_collation_actual_version(oid) FROM pg_database WHERE datname='risklens'")
  [ "${cv%/*}" = "${cv#*/}" ] && ok "previous-image data: collation version stored/actual $cv" || bad "collation version $cv"
  q "SELECT bt_index_check('t_name', true)" >/dev/null && ok "previous-image data: amcheck index consistent" || bad "amcheck"
  docker logs "$P-pg" 2>&1 | grep -qi "collation version mismatch" && bad "collation warning logged" || ok "previous-image data: no collation warning"
  check_users previous-image
else bad "new image did not start on previous-image data"; docker logs "$P-pg" 2>&1 | tail -5; fi

# 3. Clean shutdown and restart
docker stop -t 30 "$P-pg" >/dev/null
code=$(docker inspect -f '{{.State.ExitCode}}' "$P-pg")
docker logs "$P-pg" 2>&1 | tail -3 | grep -q "database system is shut down" && [ "$code" = 0 ] \
  && ok "shutdown: clean (exit $code, 'database system is shut down')" || bad "shutdown: exit $code"
docker start "$P-pg" >/dev/null
for i in $(seq 1 60); do docker exec "$P-pg" pg_isready -U risklens -h 127.0.0.1 >/dev/null 2>&1 && break; sleep 1; done
log=$(docker logs "$P-pg" 2>&1 | tail -6)
if echo "$log" | grep -q "database system was shut down at" && ! echo "$log" | grep -qiE "not properly shut down|redo starts|automatic recovery"; then
  ok "restart: no crash recovery; rows $(q 'SELECT count(*) FROM t')"
else bad "restart log: $log"; fi
check_users restart
[ $FAIL = 0 ] && echo "ALL PASSED" || echo "SOME CHECKS FAILED"
exit $FAIL

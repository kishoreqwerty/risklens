#!/bin/sh
# Container image vulnerability scan (Phase 7). Same command locally and in CI (.github/workflows/ci.yml).
#
# RiskLens builds two images; each is built and scanned once:
#   app  Dockerfile     used by api, trainer, publisher, case-consumer, feature-worker, investigation-worker,
#                       live-investigation-test and live-evaluation (Compose builds them from the same context)
#   db   db/Dockerfile  used by db (PostgreSQL 16 + pgvector)
# Third-party images pulled unchanged (kafka, redis, dex, prometheus, grafana, jaeger) are not built here.
#
# Images are built under isolated tags (risklens-scan/<name>:<SCAN_TAG>), never the tags the development stack
# runs, and are never pushed. --pull fetches the current base images, as a fresh CI runner does, so a local
# scan matches CI (this refreshes the local python:3.12-slim / postgres:16-bookworm tags; running containers
# are not affected). Trivy runs from its official image, pinned by version and digest.
#
# Policy (scripts/image_scan_policy.py): exit 2 on fixable HIGH/CRITICAL findings; unfixed HIGH/CRITICAL are
# reported separately; exit 1 on any build, scanner or vulnerability-database error. Reports (JSON per image,
# a Trivy table per image, summary.md/summary.json) are written to SCAN_OUT even when the policy fails.
#
#   ./scripts/image_scan.sh                                   # build and scan both images
#   SCAN_ONLY="old=python:3.8.0-slim" ./scripts/image_scan.sh  # scan existing image refs instead (no build)
set -u
cd "$(dirname "$0")/.."
TRIVY_VERSION=0.77.0
TRIVY_IMAGE="aquasec/trivy:${TRIVY_VERSION}@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36"
TAG="${SCAN_TAG:-local}"
OUT="${SCAN_OUT:-artifacts/image-scan/$(date -u +%Y%m%dT%H%M%SZ)}"
CACHE="${TRIVY_CACHE_VOLUME:-risklens-trivy-cache}"   # vulnerability DB cache (a named Docker volume)
mkdir -p "$OUT" && OUT=$(cd "$OUT" && pwd)
log() { echo "$(date -u +%H:%M:%S) $*" | tee -a "$OUT/scan.log"; }
error() { log "ERROR: $*"; printf '# Container image scan\n\n**Result: ERROR**\n\n- %s\n' "$*" > "$OUT/summary.md"; exit 1; }
trivy() {
  # TRIVY_DB_REPOSITORY (optional) selects a vulnerability-DB mirror; otherwise Trivy's default is used.
  docker run --rm -v /var/run/docker.sock:/var/run/docker.sock -v "$CACHE":/root/.cache -v "$OUT":/out \
    ${TRIVY_DB_REPOSITORY:+-e TRIVY_DB_REPOSITORY="$TRIVY_DB_REPOSITORY"} "$TRIVY_IMAGE" "$@"
}

if [ -n "${SCAN_ONLY:-}" ]; then
  TARGETS="$SCAN_ONLY"
else
  TARGETS="app=risklens-scan/app:$TAG db=risklens-scan/db:$TAG"
  log "building app (Dockerfile) as risklens-scan/app:$TAG"
  docker build --pull -q -t "risklens-scan/app:$TAG" . >> "$OUT/scan.log" 2>&1 || error "build of the app image failed"
  log "building db (db/Dockerfile) as risklens-scan/db:$TAG"
  docker build --pull -q -t "risklens-scan/db:$TAG" db >> "$OUT/scan.log" 2>&1 || error "build of the db image failed"
fi

log "scanner: Trivy $TRIVY_VERSION ($TRIVY_IMAGE)"
trivy image --download-db-only --no-progress >> "$OUT/scan.log" 2>&1 \
  || error "vulnerability database download failed (Trivy exit $?); see scan.log"
trivy version --format json > "$OUT/trivy-version.json" 2>> "$OUT/scan.log" || error "trivy version failed"
python3 -c "import json,sys; d=json.load(open(sys.argv[1])); db=d.get('VulnerabilityDB') or {}; \
print('vulnerability DB: version', db.get('Version'), 'updated', db.get('UpdatedAt'), 'next update', db.get('NextUpdate'))" \
  "$OUT/trivy-version.json" | tee -a "$OUT/scan.log"

NAMES=""
for target in $TARGETS; do
  name=${target%%=*}; ref=${target#*=}
  NAMES="$NAMES $name"
  log "scanning $name ($ref, $(docker image inspect "$ref" --format '{{.Id}}' 2>/dev/null | cut -c1-19))"
  # One scan per image: OS packages and language packages, HIGH and CRITICAL, fixed and unfixed. The policy is
  # applied to this JSON; the scanner's own exit code only signals errors here.
  trivy image --skip-db-update --no-progress --scanners vuln --severity HIGH,CRITICAL --format json \
    --output "/out/$name.json" --exit-code 0 "$ref" >> "$OUT/scan.log" 2>&1 \
    || error "Trivy failed on $name ($ref, exit $?); see scan.log"
  trivy convert --format table --output "/out/$name.txt" "/out/$name.json" >> "$OUT/scan.log" 2>&1 \
    || error "could not render the $name report"
done

# shellcheck disable=SC2086 # NAMES is a list of words
python3 scripts/image_scan_policy.py "$OUT" $NAMES | tee -a "$OUT/scan.log"
code=$(python3 -c "import json,sys; print({'pass': 0, 'fail': 2}.get(json.load(open(sys.argv[1]))['result'], 1))" "$OUT/summary.json")
log "reports in $OUT (summary.md, <image>.txt, <image>.json); exit $code"
exit "$code"

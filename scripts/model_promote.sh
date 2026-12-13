#!/bin/sh
# Model promotion and rollback for the API (Phase 7). docs/OPERATIONS.md, "Model promotion and rollback".
#
#   ./scripts/model_promote.sh status                       # what the running API serves (GET /health/model)
#   ./scripts/model_promote.sh validate artifacts/models/X  # the API's own startup checks, in the API image
#   ./scripts/model_promote.sh promote  artifacts/models/X  # validate -> recreate the API -> verify -> record
#   ./scripts/model_promote.sh rollback                     # back to the bundle that served before the last promotion
#
# Uses the existing deployment mechanism: MODEL_BUNDLE_PATH=<dir> docker compose up -d --wait api (the API is
# recreated, a short outage). A candidate that fails validation is refused before the API is touched, so the
# serving model is unchanged. If the recreated API does not serve the expected version, the previous bundle is
# restored automatically. Each promotion or rollback is appended to PROMOTION_LOG.
#
# Environment: API_URL (default http://127.0.0.1:${API_PORT:-8000}); PROMOTION_LOG (default
# artifacts/model-promotions.jsonl); COMPOSE_PROJECT_NAME selects another Compose project (the drill uses one).
# MODEL_BUNDLE_PATH set this way applies to this recreate only: also set it in .env so that a later
# `docker compose up` keeps the promoted bundle (this script warns when .env differs; it never edits .env).
set -u
cd "$(dirname "$0")/.."
API_URL="${API_URL:-http://127.0.0.1:${API_PORT:-8000}}"
LOG="${PROMOTION_LOG:-artifacts/model-promotions.jsonl}"
host() { python3 scripts/model_promote.py "$@"; }
field() { python3 -c "import json,sys; v=json.loads(sys.argv[1]).get(sys.argv[2]); print('' if v is None else v)" "$1" "$2"; }
fail() { echo "ERROR: $*" >&2; exit 1; }

validate() {  # bundle dir -> prints the validation JSON; exit 1 with the reason on failure
  [ -d "$1" ] || { echo "INVALID candidate $1: not a directory under the repository (bundles are mounted from ./artifacts)" >&2; return 1; }
  case "$1" in artifacts/*) ;; *) echo "INVALID candidate $1: must be under artifacts/ (the only directory mounted into the API)" >&2; return 1 ;; esac
  docker compose run --rm --no-deps -T api python -m scripts.model_promote validate "$1"
}
serving_version() {  # -> model version, or rules-only
  s=$(host status --api "$API_URL") || return 1
  [ "$(field "$s" status)" = loaded ] && field "$s" model_version || echo rules-only
}
recreate() {  # bundle dir ("" = rules-only)
  MODEL_BUNDLE_PATH="$1" docker compose up -d --wait api
}
switch() {  # target dir ("" = rules-only), expected version, action
  from_path=$(docker compose exec -T api printenv MODEL_BUNDLE_PATH 2>/dev/null || true)
  from_version=$(serving_version) || fail "the API at $API_URL is not reachable; nothing changed"
  echo "switching: $from_version (${from_path:-no bundle}) -> $2 (${1:-no bundle})"
  if ! recreate "$1" || ! host verify --api "$API_URL" --expect "$2"; then
    echo "ERROR: the API does not serve $2 after the switch; restoring ${from_path:-rules-only}" >&2
    recreate "$from_path" && host verify --api "$API_URL" --expect "$from_version" \
      && fail "$3 failed; the previous model $from_version is serving again" \
      || fail "$3 failed AND the previous model could not be restored; check docker compose logs api"
  fi
  host record --log "$LOG" --action "$3" --from-path "$from_path" --from-version "$from_version" \
    --to-path "$1" --to-version "$2" > /dev/null
  configured=$(grep -E '^MODEL_BUNDLE_PATH=' .env 2>/dev/null | tail -1 | cut -d= -f2-)
  if [ "$configured" != "$1" ]; then
    echo "WARNING: .env has MODEL_BUNDLE_PATH='${configured}'. Set MODEL_BUNDLE_PATH=$1 there, or a later" \
         "'docker compose up' will serve '${configured:-rules-only}' instead of $2." >&2
  fi
  echo "$3 complete: the API serves $2"
}

case "${1:-}" in
  status) host status --api "$API_URL" ;;
  validate)
    [ $# -eq 2 ] || fail "usage: $0 validate <bundle-dir>"
    validate "$2" ;;
  promote)
    [ $# -eq 2 ] || fail "usage: $0 promote <bundle-dir>"
    if ! out=$(validate "$2"); then
      fail "REFUSED: $2 failed validation (reason above). The API was not touched; it still serves $(serving_version || echo '?')."
    fi
    switch "$2" "$(field "$out" model_version)" promote ;;
  rollback)
    prev=$(host previous --log "$LOG") || exit 1
    path=$(field "$prev" path); version=$(field "$prev" version)
    if [ -n "$path" ]; then
      out=$(validate "$path") || fail "REFUSED: the previous bundle $path no longer validates. The API was not touched."
      version=$(field "$out" model_version)
    else
      version=rules-only
    fi
    switch "$path" "$version" rollback ;;
  *) fail "usage: $0 status | validate <bundle-dir> | promote <bundle-dir> | rollback" ;;
esac

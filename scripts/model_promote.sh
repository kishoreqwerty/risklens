#!/bin/sh
# Model promotion and rollback for the API (Phase 7). docs/OPERATIONS.md, "Model promotion and rollback".
#
#   ./scripts/model_promote.sh status                       # what the running API serves (GET /health/model)
#   ./scripts/model_promote.sh validate artifacts/models/X  # the API's own startup checks, in the API image
#   ./scripts/model_promote.sh promote  artifacts/models/X  # validate -> recreate the API -> verify -> record
#   ./scripts/model_promote.sh rollback                     # back to the bundle that served before the last promotion
#   ./scripts/model_promote.sh shadow   artifacts/models/Y  # score Y in shadow beside the serving model (no decision change)
#   ./scripts/model_promote.sh shadow-off                   # stop shadow scoring
#   ./scripts/model_promote.sh shadow-report                # paired scores, disagreements, failures (database)
#
# promote/rollback recreate the API without a candidate unless MODEL_CANDIDATE_BUNDLE_PATH is set in .env or the shell.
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

shadow_switch() {  # candidate dir ("" = off), expected candidate version or none
  serving_path=$(docker compose exec -T api printenv MODEL_BUNDLE_PATH 2>/dev/null || true)
  serving=$(serving_version) || fail "the API at $API_URL is not reachable; nothing changed"
  echo "shadow: serving $serving (${serving_path:-no bundle}) unchanged; candidate -> ${1:-none}"
  MODEL_BUNDLE_PATH="$serving_path" MODEL_CANDIDATE_BUNDLE_PATH="$1" docker compose up -d --wait api \
    || fail "the API did not come back; check docker compose logs api"
  host verify --api "$API_URL" --expect "$serving" || fail "the serving model changed; roll back with: $0 rollback"
  host verify-candidate --api "$API_URL" --expect "$2" || fail "candidate is not ${2}; see GET /health/model"
  configured=$(grep -E '^MODEL_CANDIDATE_BUNDLE_PATH=' .env 2>/dev/null | tail -1 | cut -d= -f2-)
  [ "$configured" = "$1" ] || echo "NOTE: .env has MODEL_CANDIDATE_BUNDLE_PATH='${configured}'; a later 'docker compose up'" \
    "will use that instead." >&2
}

case "${1:-}" in
  status) host status --api "$API_URL" ;;
  shadow)
    [ $# -eq 2 ] || fail "usage: $0 shadow <bundle-dir>"
    out=$(validate "$2") || fail "REFUSED: candidate $2 failed validation (reason above). The API was not touched."
    shadow_switch "$2" "$(field "$out" model_version)" ;;
  shadow-off) shadow_switch "" none ;;
  shadow-report) shift; docker compose exec -T api python -m scripts.model_promote shadow-report "$@" ;;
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
  *) fail "usage: $0 status | validate <dir> | promote <dir> | rollback | shadow <dir> | shadow-off | shadow-report" ;;
esac

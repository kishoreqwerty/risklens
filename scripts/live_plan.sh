#!/bin/sh
# Prepare the live strategy comparison without calling any provider (evaluation/live_plan.py):
#   ./scripts/live_plan.sh freeze --scenario ... --model ... --input-usd-per-mtok ... --output-usd-per-mtok ... --cap ... --charged ...
#   ./scripts/live_plan.sh check      # does the current configuration still match the manifest?
#   ./scripts/live_plan.sh plan       # offline reservation plan -> artifacts/evaluation/live-plan-<timestamp>/
# Runs in the API image against risklens_test; reads the live ledger only to check its state.
set -eu
cd "$(dirname "$0")/.."
mkdir -p artifacts/evaluation
exec docker compose run --rm --no-deps -T \
  -v "$PWD":/app -v "$PWD/artifacts/evaluation":/app/artifacts/evaluation \
  -e LANGSMITH_TRACING=false api \
  python -c "import os, subprocess, sys; from psycopg.conninfo import make_conninfo; env=dict(os.environ); env['TEST_DATABASE_URL']=make_conninfo(env['DATABASE_URL'], dbname='risklens_test'); env['LIVE_LEDGER_DATABASE_URL']=make_conninfo(env['DATABASE_URL'], dbname='risklens_ledger'); sys.exit(subprocess.run([sys.executable, '-m', 'evaluation.live_plan', *sys.argv[1:]], env=env).returncode)" "$@"

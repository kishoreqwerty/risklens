#!/bin/sh
# Run the held-out investigation evaluation (evaluation/run.py) in the API image against the
# risklens_test database. Offline by default (fake provider; no paid calls). Reports are written to
# artifacts/evaluation/<timestamp>-<provider>/ (git-ignored). Arguments are passed to the runner:
#   ./scripts/run_evaluation.sh                          # all layers
#   ./scripts/run_evaluation.sh --layers retrieval
# Needs: `docker compose up -d --wait db` and a built `risklens-api` image (docker compose build api).
set -eu
cd "$(dirname "$0")/.."
mkdir -p artifacts/evaluation
exec docker compose run --rm --no-deps -T \
  -v "$PWD":/app -v "$PWD/artifacts/evaluation":/app/artifacts/evaluation \
  -e LANGSMITH_TRACING=false api \
  python -c "import os, subprocess, sys; from psycopg.conninfo import make_conninfo; env=dict(os.environ); env['TEST_DATABASE_URL']=make_conninfo(env['DATABASE_URL'], dbname='risklens_test'); sys.exit(subprocess.run([sys.executable, '-m', 'evaluation.run', *sys.argv[1:]], env=env).returncode)" "$@"

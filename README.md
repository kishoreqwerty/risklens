# RiskLens

RiskLens is a fraud decision and investigation platform for risk analysts. This checkpoint completes Phases 1 and 2 as a **local development system**. It is not deployed anywhere, and all data and transactions are synthetic. Its metrics describe a synthetic dataset and are not real-world fraud accuracy.

## Status

| Phase | State |
|---|---|
| 1. Transaction API, rules, persistence, idempotency, outbox | Complete, verified with the PostgreSQL integration suite and the simulator |
| 2. Data contract, models, API scoring | Complete. Training, evaluation, versioning and API scoring work. Isolation Forest stays in shadow mode |
| 3–8 | Specifications only; not started |

Current verified results, limitations and reproduction commands: docs/STATUS.md. Model results: docs/MODEL_REPORT.md. Data provenance: docs/DATA_CARD.md.

## Implemented

Phase 1:
- FastAPI transaction API with merchant-scoped API keys.
- Integer minor-unit amounts, timezone-aware timestamps, bounded identifiers.
- Allow, review, and simulated block decisions with reason codes and rule provenance.
- PostgreSQL persistence and versioned SQL migrations.
- Merchant-scoped idempotency and duplicate external-ID protection, including concurrent retries.
- Transactional outbox records prepared for a later Kafka publisher.
- Deterministic rule-demo simulator and database integration tests.

Phase 2:
- A verified, CC0-licensed **synthetic** training dataset (Sparkov-simulated card payments) with a data card.
- One shared feature contract for training and serving, with parity checks.
- Logistic regression baseline, XGBoost and Isolation Forest, trained with temporal splits and evaluated once on held-out data.
- Versioned model bundles (preprocessing + models + manifest with checksums).
- Optional API scoring. XGBoost can escalate an otherwise allowed transaction to review. The Isolation Forest anomaly score is recorded in **shadow mode only**. Every decision carries a `model_assessment` with its model provenance, or an explicit rule-only fallback reason.
- Dataset replay tool for controlled API scoring checks.

Runtime model providers: models are trained and served locally with XGBoost 3.4.1 (CPU build) and scikit-learn 1.9.1. No external model API is called in Phases 1–2.

## Planned

Kafka, Redis features, an OpenAI-backed LangGraph investigation agent, RAG, React dashboard, evaluation, monitoring, and AWS deployment. See docs/ROADMAP.md. These components are not implemented in this checkpoint.

## Start locally

Install Docker Desktop with Compose and Python 3.12. Open a terminal in this folder.

```sh
python3 scripts/setup_local.py
docker compose up -d --wait db
docker compose build api
docker compose run --rm api python -m app.database
docker compose up -d --wait api
```

Open http://localhost:8000/docs. Read `.env` locally and copy the generated demo-merchant-a key into the X-API-Key field for an endpoint. Do not publish that file.

Run the simulator:

```sh
docker compose exec -e API_BASE_URL=http://127.0.0.1:8000 api python scripts/simulate.py
```

The default 30 transactions produce 10 allow, 10 review, and 10 simulated block decisions under the supplied rules. Restarting the simulator creates a new run. Rule thresholds are demonstration settings, not calibrated fraud policy.

## Test

```sh
docker compose exec db createdb -U risklens risklens_test
docker compose exec api python -c "import os, subprocess; from psycopg.conninfo import make_conninfo; env=dict(os.environ); env['TEST_DATABASE_URL']=make_conninfo(env['DATABASE_URL'], dbname='risklens_test'); subprocess.run(['pytest','-q'],env=env,check=True)"
docker compose exec api ruff check .
```

Create the test database only once. If it already exists, run the next command. Tests clean up only their own uniquely identified merchant records. Without TEST_DATABASE_URL, database integration tests skip.

The development image sets `RUFF_CACHE_DIR=/tmp/ruff-cache` and `PYTEST_ADDOPTS="-o cache_dir=/tmp/pytest-cache"`, so checks inside the container write caches to `/tmp` instead of the source tree. Rebuild after pulling a Dockerfile change: `docker compose build api && docker compose up -d --wait api`. When running checks on the host instead, export the same two variables first.

```sh
docker compose logs --tail=100 api
docker compose stop
```

`stop` preserves data. Normal restart is `docker compose up -d --wait`. Avoid deleting the database volume unless you deliberately want to discard local data.

## Train fraud models (Phase 2, offline)

Download the dataset as described in docs/DATA_CARD.md into `data/raw/sparkov-kartik2112-v1/`, then:

```sh
docker compose --profile ml build trainer
docker compose run --rm --no-deps trainer python -m ml.train
```

Training verifies dataset checksums, builds the shared feature contract, trains logistic regression, XGBoost and Isolation Forest, and writes a versioned bundle with its manifest and evaluation report to `artifacts/models/<model_version>/`. Identical inputs produce the same version, and the command refuses to overwrite an existing bundle. See docs/MODEL_REPORT.md for recorded results.

To score transactions in the API, point it at a trained bundle (mounted read-only from `artifacts/`) and recreate the container:

```sh
MODEL_BUNDLE_PATH=artifacts/models/<model_version> docker compose up -d --wait api
```

Use `up -d`, which recreates the container. `docker compose restart api` keeps the old environment, and no rebuild is needed because bundles are mounted. Check the running model without exposing secrets:

```sh
docker compose exec api printenv MODEL_BUNDLE_PATH
docker compose logs api | grep "Loaded model"
```

The shell variable applies only to that command. A later `docker compose up` without it returns to rule-only. To keep it, add `MODEL_BUNDLE_PATH=...` to your local `.env`. Other `MODEL_*` settings are listed in `.env.example`.

### Dataset replay (development check)

`scripts/simulate.py` remains the rule-demo simulator. To send synthetic dataset rows through the API, with their real categories, amounts, timestamps and account history:

```sh
python3 scripts/setup_replay.py            # once: creates git-ignored .env.replay (dev merchant key)
docker compose up -d --wait api            # recreate so the API loads the dev merchant
docker compose --profile ml run --rm --no-deps trainer python -m scripts.replay_dataset --label rules-only
MODEL_BUNDLE_PATH=artifacts/models/<model_version> docker compose up -d --wait api
docker compose --profile ml run --rm --no-deps trainer python -m scripts.replay_dataset --label model
```

Size options: `--accounts` (default 40), `--start` (2020-07-01T00:00:00Z), `--days` (7) and `--seed`. The 30 days before the start are replayed first as history. Results go to `artifacts/replays/<run_id>/`: `summary.json`, `requests.jsonl`, and `labels.csv`, which holds labels that are never sent to the API. Without a bundle, decisions are rule-only and record `model_assessment.status = "unavailable"`. After pulling this version, run the migration command again (`docker compose run --rm api python -m app.database`): migration 002 adds indexed history columns and leaves stored decisions and events unchanged.

## Configuration

`.env` holds connection settings, generated credentials, port, and simulator parameters. `config/rules.json` holds policy thresholds and categories. Restart the API after changing settings. `rules_digest` identifies exact rule content even if a version label is reused.

The API accepts only a currency code and amount, not bank credentials or card numbers. Unsupported currencies route to review. Phase 1 creates no real payment holds, customer messages, or financial transfers.

## Documentation

- docs/ARCHITECTURE.md
- docs/ROADMAP.md
- docs/API.md
- docs/DATA_PLAN.md
- docs/DATA_CARD.md
- docs/MODEL_REPORT.md
- docs/AGENT_DESIGN.md
- docs/EVALUATION.md
- docs/OPERATIONS.md
- docs/STATUS.md
- docs/phases/01-foundation.md through 08-cloud.md

## Engineering boundaries

The local development image includes test tools. Connections are opened per request in this foundation. Pooling, distributed rate limiting, role-based analyst authentication, monitoring, and deployment hardening have later acceptance gates. The API binds to localhost in Compose. Publish only after those gates are completed.

Build and test on Python 3.12. Exact Python dependency versions are recorded in the lock files. Container tags should be pinned to tested digests before a public deployment.

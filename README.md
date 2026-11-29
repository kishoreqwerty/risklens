# RiskLens

RiskLens is a fraud decision and investigation platform for risk analysts. Phases 1–4 are implemented as a **local development system**. It is not deployed anywhere, and all data and transactions are synthetic. Its metrics describe a synthetic dataset and are not real-world fraud accuracy.

## Status

| Phase | State |
|---|---|
| 1. Transaction API, rules, persistence, idempotency, outbox | Complete, verified with the PostgreSQL integration suite and the simulator |
| 2. Data contract, models, API scoring | Complete. Training, evaluation, versioning and API scoring work. Isolation Forest stays in shadow mode |
| 3. Kafka outbox publishing, review cases, Redis features | Implemented and verified against real Kafka, Redis and PostgreSQL. Redis features run in shadow mode; PostgreSQL stays the serving feature source |
| 4. Investigation agent, RAG, case APIs | Implemented and verified offline (full suite with fake providers against real PostgreSQL/pgvector, Kafka and Redis). Two opt-in live runs; neither ended complete (see below). Live calls are disabled by default |
| 5–8 | Specifications only; not started |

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

Phase 3:
- Outbox publisher to Kafka: acknowledged-then-marked, safe with concurrent publishers, at-least-once delivery (duplicates possible and handled), partitioned by merchant + account.
- Review-case consumer: exactly one durable case per review or simulated-block transaction, enforced by database constraints. Offsets are committed after the database commit; merchant integrity is checked; decision, simulated action and analyst disposition are kept separate. Includes a reconciliation command.
- Redis feature store and worker implementing the same feature contract from prior account events. Atomic deduplication, an explicit late-event and retention policy, applied watermarks, and an automatic rebuild from PostgreSQL after data loss.
- Configurable feature source (`FEATURE_SOURCE=postgres|redis`) and Redis shadow mode, with explicit stale/missing-feature fallback to rule-only decisions.

Phase 4:
- One LangGraph ReAct-style investigation agent. The model picks a read-only tool, observes the result, then calls another tool or submits a structured result. Rounds, tool calls, input/output tokens, elapsed time and retries are bounded. Checkpoints are stored in PostgreSQL, jobs are deduplicated, and workers resume after a restart.
- Four tenant-scoped read-only tools: transaction evidence (decision-time snapshot), account history (retrieved now), fraud-pattern indicators, and playbook retrieval.
- Retrieval over a small, clearly synthetic playbook corpus in PostgreSQL + pgvector, with versioned documents, chunks and indexes. Today it uses deterministic hashed word vectors, i.e. lexical matching, not a semantic embedding model.
- Validated results: schema checks and checks that every cited evidence ID was returned by a tool. Incomplete and failed runs record actionable reasons.
- Merchant-scoped case APIs: list and read cases, start an investigation (idempotent), read its result, and ask bounded case questions.
- Providers: OpenAI (backend-only credentials, disabled by default) and a deterministic fake provider for offline tests. Fake-provider results say nothing about real model quality.

**Phase 4 verification status** (details in docs/STATUS.md):
- **Full regression suite:** 174 passed, 1 skipped, 0 warnings, ruff clean. The skip is the intentionally disabled paid live test.
- **Two live investigations ran** (`gpt-5.4-mini-2026-03-17`, synthetic case); **neither ended complete**. Run 1 was truncated. Run 2 ended `MODEL_REPORTED_INSUFFICIENT_EVIDENCE`.
- **Demonstrated live:** money handling (USD 1000.00 from 100000 minor units) and recovery from a truncated final output.
- **Verified offline only:** the latest completion semantics, i.e. application-checked required evidence and "complete ≠ fraud verdict".
- **Retrieval:** lexical hashed vectors, not semantic embeddings. Guidance retrieval was **not** exercised in either live run.
- **Limits of the checks:** the deterministic keyword, money, novelty and required-evidence checks are limited safeguards. They are not proof that every generated claim is correct; analyst review is required.
- **Future live tests:** rebuild the live-test image first (`docker compose --profile live-test build live-investigation-test`), because `docker compose run` reuses an existing image with older code.

Runtime model providers: models are trained and served locally with XGBoost 3.4.1 (CPU build) and scikit-learn 1.9.1. No external model API is called in Phases 1–3. Phase 4 can call the OpenAI API only when explicitly enabled (see docs/OPERATIONS.md); it is off by default.

## Planned

React dashboard, evaluation, monitoring, and AWS deployment. See docs/ROADMAP.md. These components are not implemented in this checkpoint.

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
# Phase 3 infrastructure tests need Kafka and Redis (Redis database 15 is reserved for tests):
docker compose --profile streaming up -d --wait kafka redis
docker compose exec -e TEST_KAFKA_BOOTSTRAP_SERVERS=kafka:9092 -e TEST_REDIS_URL=redis://redis:6379/15 api python -c "import os, subprocess; from psycopg.conninfo import make_conninfo; env=dict(os.environ); env['TEST_DATABASE_URL']=make_conninfo(env['DATABASE_URL'], dbname='risklens_test'); subprocess.run(['pytest','-q','-rs'],env=env,check=True)"
```

Create the test database only once. If it already exists, run the next command. Tests clean up only their own uniquely identified merchant records. Without TEST_DATABASE_URL, database integration tests skip; without TEST_KAFKA_BOOTSTRAP_SERVERS and TEST_REDIS_URL, the streaming tests skip. `-rs` lists any skips.

The development image sets `RUFF_CACHE_DIR=/tmp/ruff-cache` and `PYTEST_ADDOPTS="-o cache_dir=/tmp/pytest-cache"`, so checks inside the container write caches to `/tmp` instead of the source tree. Rebuild after pulling a Dockerfile change: `docker compose build api && docker compose up -d --wait api`. When running checks on the host instead, export the same two variables first.

```sh
docker compose logs --tail=100 api
docker compose stop
```

`stop` preserves data in configured persistent volumes (the PostgreSQL volume `postgres_data`). Redis feature state is in memory only and is rebuilt from PostgreSQL after a restart; see docs/OPERATIONS.md for what Kafka and Redis keep. Normal restart is `docker compose up -d --wait`. Avoid deleting the database volume unless you deliberately want to discard local data.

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

## Streaming (Phase 3)

```sh
docker compose run --rm api python -m app.database                     # migration 003
docker compose --profile streaming up -d --wait kafka redis
docker compose --profile streaming up -d publisher case-consumer feature-worker
docker compose --profile ml run --rm --no-deps trainer python -m scripts.streaming_report
docker compose --profile streaming stop publisher case-consumer feature-worker kafka redis
```

Redis shadow mode (decisions still use PostgreSQL features): `FEATURE_SHADOW_SOURCE=redis docker compose up -d --wait api`. The Redis feature source (`FEATURE_SOURCE=redis`) is implemented but not recommended yet. See docs/STATUS.md for the measured fallback rate, and docs/OPERATIONS.md for recovery.

## Investigations (Phase 4)

```sh
docker compose build db && docker compose up -d --wait db              # adds pgvector; keeps the data volume
docker compose run --rm api python -m app.database                      # migration 004
docker compose run --rm --no-deps api python -m investigation.rag ingest
INVESTIGATION_PROVIDER=fake docker compose --profile investigation up -d investigation-worker
```

Then `POST /v1/cases/{case_id}/investigations` and poll `GET /v1/cases/{case_id}/investigations/{job_id}` (docs/API.md). With the default `INVESTIGATION_PROVIDER=disabled`, jobs fail with `PROVIDER_DISABLED`.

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

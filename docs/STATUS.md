# Current implementation status

Updated 2026-11-28.

## Current phase

Checkpoint: Phases 1 and 2 are complete and verified locally. Phase 3 has not started.

- **Phase 1 (complete):** transaction API, rules, PostgreSQL persistence, idempotency (including concurrent retries), audit records and transactional outbox.
- **Phase 2 (complete):** synthetic-dataset training and evaluation, versioned model bundles, and optional API scoring with a rule-only fallback. **Isolation Forest stays in shadow mode**; its redesign is a separate, separately evaluated follow-up.
- Everything runs as a local Docker Compose development system. Nothing is deployed. All data and transactions are synthetic, and no result here is a real-world fraud-accuracy claim.

## Phase 1 local validation (Docker Desktop, PostgreSQL 16)

Recorded from the user's local run before Phase 2 work: simulator 30 submissions → 10 allow, 10 review, 10 simulated block; PostgreSQL suite 21 passed; `ruff check .` passed; one HTTPX test-client deprecation warning (recorded, not suppressed).

The development Dockerfile sets `RUFF_CACHE_DIR=/tmp/ruff-cache` and `PYTEST_ADDOPTS="-o cache_dir=/tmp/pytest-cache"`. Verified after running both tools: no `/app/.pytest_cache` or `/app/.ruff_cache` exists.

## Idempotency race fix (Phase 1 code, found during Phase 2)

Problem: under CPU load, concurrent identical retries could return `409 External transaction ID already exists` instead of a replay (8 of 15 reproduction trials). `ON CONFLICT` covers only the idempotency key, so a concurrent duplicate could fail on the external-ID unique index.

Fix, reviewed in step 6 (`app/main.py`):
- The `UniqueViolation` handler runs only after the failed connection block has exited, which rolls back its transaction.
- It then re-reads by `merchant_id` + `idempotency_key` in a new transaction. A matching payload returns the original decision (200, `Idempotency-Replayed: true`). A changed payload returns 409. No row means a genuine duplicate external ID under another key, which returns 409.

Tests:
- `test_unique_violation_recovers_only_after_rollback` simulates the race deterministically. For all three outcomes it asserts the order (rolled back, then re-read) and exactly one transaction, audit record and outbox event.
- `test_concurrent_duplicates_never_conflict_on_external_id` runs 10 trials × 8 concurrent requests and asserts exactly 10 rows in each table.
- `test_concurrent_retries_with_model` runs 5 trials × 8 concurrent requests with the model on.
- Reproduction script after the fix: 15/15 trials correct.

## Phase 2 included behavior

Data and training (done earlier in this phase):
- Dataset: Sparkov-simulated card payments, Kaggle `kartik2112/fraud-detection` v1, CC0. Checksums are pinned. These are synthetic rows, not real transactions (docs/DATA_CARD.md).
- Shared feature contract `txn-features-v1`: serving implementation `app/features.py`, bulk implementation `ml/features.py`.
- `python -m ml.train`: temporal splits with 30-day gaps, training-only preprocessing, logistic regression, XGBoost and Isolation Forest, validation-selected thresholds, one held-out test evaluation, account-level bootstrap intervals, slices, parity check, and a versioned bundle with checksums.

API scoring (step 6):
- `app/scoring.py` loads and validates the bundle **once per process** from `create_app`. Validation covers checksums, feature schema, feature names and counts, finite thresholds and a probe score, with one inference thread per request. Model I/O never happens in request handlers.
- Configuration is in environment variables only: `MODEL_BUNDLE_PATH`, `MODEL_REQUIRED`, `MODEL_FRAUD_REVIEW_THRESHOLD` and `MODEL_ANOMALY_REVIEW_THRESHOLD` (empty means use the validation-selected values in the manifest), `MODEL_ANOMALY_POLICY_ENABLED` (default false), `MODEL_FEATURE_MAX_LAG_SECONDS` (60), `MODEL_HISTORY_MAX_ROWS` (2000). Compose mounts `artifacts/` read-only into the API.
- Decision policy (`app/model_policy.py`, documented in docs/API.md):
  - Rule review/block outcomes and reason codes are preserved.
  - XGBoost may escalate only an otherwise allowed transaction to review (`MODEL_FRAUD_SCORE_REVIEW`).
  - Isolation Forest runs in shadow mode.
  - A rule-only fallback applies whenever the status is not `scored`, with the reason in `fallback_reason`.
  - The model never blocks.
- Response: optional `model_assessment` (null on older stored decisions). It contains status, model_version, feature_schema_version, feature_as_of, fraud_probability, fraud_review_threshold, anomaly_score, anomaly_policy_enabled and fallback_reason. A schema validator enforces that missing scores are null and never zero.
- Fallback reasons:
  - `unavailable`: `MODEL_NOT_CONFIGURED`, `MODEL_LOAD_FAILED`, `MODEL_SCORING_ERROR`
  - `stale_features`: `FEATURE_SNAPSHOT_BEHIND_EVENT`
  - `invalid_features`: `CURRENCY_NOT_IN_FEATURE_CONTRACT`, `CATEGORY_NOT_IN_TRAINING_VOCABULARY`, `HISTORY_LIMIT_EXCEEDED`, `HISTORY_ROW_INVALID`, `NON_FINITE_FEATURE`
- History before Redis: PostgreSQL rows for the same merchant and account with occurred_at in `[floor(t) − 30d, floor(t))`, read in the request transaction after recording `statement_timestamp()` as feature_as_of. Migration `002_account_history.sql` adds indexed `account_id`/`occurred_at` columns backfilled from the stored request JSON. Every feature is computable from prior information only; no zeros or invented history (docs/ARCHITECTURE.md, Model scoring).
- Events: new outbox events use `schema_version` 2, which adds `decision.model_assessment` and `model_features` (null when not scored). Version-1 events are untouched. Retries return the stored decision and are not re-scored, so a model change never alters an earlier result or adds events.
- Dependencies: the runtime lock adds numpy 2.5.5, scikit-learn 1.9.1 and xgboost-cpu 3.4.1. pandas stays training-only (`requirements-ml.in`). Serving was verified with pandas imports blocked; xgboost imports pandas only opportunistically when it is installed.

## Phase 2 results (model fraud-txn-features-v1-61b6f9ff0483, held-out test, synthetic rows)

This version's artifacts are byte-identical to the earlier `…-71667ca998a6`, and all metrics and thresholds are identical. Its identifier changed because policy and module source files changed. Full tables and the interval method are in docs/MODEL_REPORT.md.

| Policy / model | PR-AUC (95% account bootstrap) | Review rate | Precision | Recall |
|---|---|---|---|---|
| Rules (demo-rules-v1) | n/a | 0.28% | 0.174 | 0.129 |
| Logistic regression | 0.577 (0.532–0.616) | 0.64% | 0.379 | 0.625 |
| XGBoost | 0.918 (0.900–0.933) | 0.66% | 0.545 | 0.930 |
| Isolation Forest | 0.009 (0.007–0.010) | 4.52% | 0.010 | 0.121 |
| **Serving policy** (rules + XGBoost escalation, anomaly shadow) | n/a | 0.85% | 0.427 | 0.936 |
| Reference: anomaly-only review enabled | n/a | 5.28% | 0.069 | 0.944 |

No threshold was tuned on the test set.

## Controlled API scoring check (2026-11-28)

**Score validation.**
- Unavailable scores are null; the schema rejects 0.0 on unscored assessments.
- Regression test `test_successful_zero_scores_stay_zero_not_null`: a successful score of exactly 0.0 stays 0.0 through scoring and serialization. With the (non-default) anomaly policy enabled, a 0.0 anomaly score still counts as a real score, unlike null.

**Model activation through Compose (verified step by step).**
- `MODEL_BUNDLE_PATH` reaches the container through `environment:` in compose.yaml. `docker compose exec api printenv MODEL_BUNDLE_PATH` showed the value.
- The bundle exists inside the container: the manifest is present, and `/app/artifacts` is mounted read-only (virtiofs, ro).
- `docker compose restart api` with a new value kept the same container and the old (empty) value.
- `docker compose up -d --wait api` recreated the container from the same image, and the new value applied. No rebuild is needed for setting or bundle changes; code changes need `docker compose build api`.
- The running version is confirmed without secrets in the startup log: `Loaded model fraud-txn-features-v1-61b6f9ff0483 (fraud threshold 0.0324602, anomaly policy shadow)`.
- Working command: `MODEL_BUNDLE_PATH=artifacts/models/fraud-txn-features-v1-61b6f9ff0483 docker compose up -d --wait api`.

**Dataset replay.**
- New `scripts/replay_dataset.py`; the rule-demo simulator is unchanged.
- Development merchant `dataset-replay-dev`, keyed in the git-ignored `.env.replay` created by `scripts/setup_replay.py`. It is merged through the new `DEV_MERCHANT_API_KEYS` setting, so `.env` was not modified.
- Size is configurable (default: 40 accounts, 2020-07-01 + 7 days, 30-day history replayed first).
- Results (synthetic rows, not customer traffic). Full tables are in docs/MODEL_REPORT.md:
  - Window: 888/888 scored, 0 fallbacks. 883 allow, 3 review and 1 block kept from rules; 1 escalated by the model. History phase: 4,110 scored, 62 escalated.
  - XGBoost (window): median 1.7e-5, p99 0.0069, max 0.087. Isolation Forest (shadow): median 0.417, max 0.517, 1 above the manifest threshold, with no effect on decisions.
  - Feature parity: 888/888 window rows matched offline features exactly (maximum difference 0.0) on both the replayed rows and the full dataset; all 4,998 rows matched on the replayed rows.
  - Latency at concurrency 1, client-side including Docker network, 0 errors in 4 runs of 4,998 requests each. Window p50/p95/p99 in ms: rules-only 9.67/22.35/29.42 and 5.67/10.23/18.73; model 13.88/23.66/41.27 and 14.31/32.68/47.59. One model run had uninvestigated history-phase outliers up to 2.15 s.
  - Labels are never sent: 0 of 19,992 stored replay requests contain a label field.

**Affected development decisions.** Simulator run `f169744e5a724d559db801277c9877c8` on `demo-merchant-a` had 30 `demo_retail` transactions scored before the category check existed. 7 were escalated allow → review by the model. Their IDs are listed in docs/MODEL_REPORT.md, finding 5. They are preserved as stored, not deleted or rewritten.

**Concurrency limitation.** Documented in docs/ARCHITECTURE.md (event-time versus commit-visible history) and carried into docs/phases/03-streaming.md as consistency requirements. There is no per-account serialization and no strict velocity enforcement. Velocity features can undercount under concurrent or late-arriving same-account traffic.

## Verification completed (2026-11-28, Apple M5 Pro host, Docker Desktop aarch64 VM with 15 CPUs / 8 GB)

Checkpoint run, after the credential rotation:
- `docker compose exec api ruff check .`: all checks passed.
- PostgreSQL suite (README command): **74 passed, 0 skipped**, 1 warning. The warning is `StarletteDeprecationWarning: Using httpx with starlette.testclient is deprecated`, from the test client, not application code. Per file: test_api 11, test_api_models 10, test_validation 9, test_rules 5, test_scoring 11, test_model_policy 12, test_features 5, test_ml_pipeline 11.
- The same suite in a clean container from the built image (no `.env` or `.env.replay`; only TEST_DATABASE_URL, as in CI): 74 passed, 1 warning (same). The image contains no `.env` files or credentials.
- Rule-demo simulator: 10 allow / 10 review / 10 block. The API is in rule-only mode.
- Earlier in this phase, the suite also passed (74) with the service in model mode.
- The 60 version-1 legacy records have an identical decision digest after all later traffic. `/app/.pytest_cache` and `/app/.ruff_cache` are absent after the checks.
- Earlier Phase 2 evidence still applies: migration 002 preserved records; retraining produced byte-identical artifacts; training/serving parity on 3,088 rows was 0.0; the idempotency race fix is covered by deterministic and repeated concurrency tests.

**Controlled replay summary:** 4,998 synthetic dataset rows through the API per run: 4,110 history-context rows and 888 evaluation rows, each with complete 30-day history. Four interleaved runs, 0 errors. Model runs: 888/888 evaluation rows scored, exact feature parity, 1 model escalation. Details are above and in docs/MODEL_REPORT.md.

**Credential rotation:** the two local demo-merchant API keys were rotated after they appeared in development tool output. Merchant IDs, stored records, other settings and the replay merchant are unchanged. After recreating the API, new keys return 200 and old keys return 401. No credential is recorded in this repository.

## Reproduction commands

```sh
# Checks
docker compose build api
docker compose up -d --wait api
docker compose exec api ruff check .
docker compose exec api python -c "import os, subprocess; from psycopg.conninfo import make_conninfo; env=dict(os.environ); env['TEST_DATABASE_URL']=make_conninfo(env['DATABASE_URL'], dbname='risklens_test'); subprocess.run(['pytest','-q'],env=env,check=True)"

# Controlled scoring check (dataset in data/raw/sparkov-kartik2112-v1, bundle in artifacts/models)
python3 scripts/setup_replay.py
docker compose --profile ml build trainer
docker compose up -d --wait api
docker compose --profile ml run --rm --no-deps trainer python -m scripts.replay_dataset --label rules-only
MODEL_BUNDLE_PATH=artifacts/models/fraud-txn-features-v1-61b6f9ff0483 docker compose up -d --wait api
docker compose exec api printenv MODEL_BUNDLE_PATH
docker compose logs api | grep "Loaded model"
docker compose --profile ml run --rm --no-deps trainer python -m scripts.replay_dataset --label model
docker compose up -d --wait api   # back to rule-only (no MODEL_BUNDLE_PATH in the shell or .env)
```

Each replay writes `artifacts/replays/<run_id>/summary.json`. Repeat runs give identical decisions and features. Latency varies between runs.

## Pending work and limitations

1. **Same-account concurrency.** Features use commit-visible history (rows committed when scoring starts), not complete event-time history. Concurrent or late-arriving transactions for one account are not visible to each other, so velocity features can undercount. There is no per-account serialization and no strict velocity enforcement. Phase 3 must meet the consistency requirements in docs/phases/03-streaming.md.
2. **Anomaly model.** The Isolation Forest score follows seasonal volume (it flagged 14% of December test rows). It runs in shadow mode only. Keep MODEL_ANOMALY_POLICY_ENABLED=false until a redesigned signal is evaluated on validation data and then once on a fresh held-out window.
3. **Latency.** Measured only at concurrency 1 on one development machine; scoring added roughly 4–10 ms at p50. One model replay run had uninvestigated outliers of about 1 s and 2.15 s. Not measured: load, concurrency, or production-like infrastructure.
4. **Data and model scope.** Synthetic single-generator data; assumed USD/UTC and 30-day label maturity; temporal rather than account-disjoint split; uncalibrated probabilities; one validation/test window. The bootstrap intervals reflect only their resampling assumptions. Rule-demo simulator traffic is never scored (unseen category, rule-only fallback); use the dataset replay instead.
5. Isolation Forest is stored with joblib/pickle. Load only trusted local bundles; checksums are enforced before loading.
6. The test client emits the HTTPX deprecation warning noted above.

No Kafka publisher, Redis feature worker, LangGraph agent, RAG index, React dashboard, telemetry stack or AWS deployment exists yet. Outbox records remain pending until Phase 3.

## Next action

Commit and push this checkpoint (the repository has no remote configured yet). Then choose between the anomaly redesign and Phase 3.

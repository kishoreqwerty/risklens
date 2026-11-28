# Current implementation status

Updated 2026-11-28.

## Current phase

Phases 1–3 are implemented and verified locally. Phase 3 (Kafka outbox publishing, review cases, Redis behavioral features) is awaiting review; Phase 4 has not started.

- **Phase 1 (complete):** transaction API, rules, PostgreSQL persistence, idempotency (including concurrent retries), audit records and transactional outbox.
- **Phase 2 (complete):** synthetic-dataset training and evaluation, versioned model bundles, and optional API scoring with a rule-only fallback. Isolation Forest stays in shadow mode.
- **Phase 3 (implemented, verified):** publisher, case consumer, Redis feature worker, a feature-source switch, and Redis shadow mode. **PostgreSQL remains the serving feature source.** The Redis source is not enabled; see the measured fallback rate below.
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

## Phase 3 results (2026-11-28)

**Checkpoint evidence summary**
- Tests: 101 passed, 0 failed, 0 skipped (1 test-client deprecation warning), including 16 tests against real PostgreSQL, Kafka and Redis. Ruff: all checks passed.
- Recovery and deduplication:
  - Duplicate publications after a publisher crash between acknowledgement and marking produced exactly one case each (test).
  - A case-consumer crash before the offset commit produced one case each (test).
  - Live SIGKILLs of the publisher, case consumer and feature worker, plus a real Redis restart: 0 lost events, 0 duplicate cases, 0 consume-time feature mismatches.
- Serving: **PostgreSQL remains the serving feature source.** The Redis feature source is implemented and tested but **disabled** (`FEATURE_SOURCE=postgres`). Redis shadow mode is off in the final configuration.
- Replays: the full 40-account replay was **stopped early** (2,803 of 4,998 rows) and ran before the watermark fix. A smaller 10-account replay (1,253 rows) ran after it. See "Runs at a glance".
- All performance and latency numbers come from an **overloaded shared Docker VM** and are indicative only.
- **GitHub CI has not run** with the new Kafka and Redis services; only the Kafka service configuration was checked locally.
- The PostgreSQL backend termination (signal 13) during verification is **unresolved**. Data integrity afterwards was verified by checksums.


Environment: Apple M5 Pro host, Docker Desktop VM with 15 CPUs and 8 GB, Kafka 4.1.1 (single KRaft node), Redis 8.2.3, PostgreSQL 16. The VM was shared with unrelated Compose projects; one container (`payments-control-plane`) used about 885% CPU and 3.9 GiB. Host load reached about 33. Timing figures below were measured under that contention.

**Migration 003** applied to the development database. The 20,206 pre-existing transactions, outbox events and audit records were checksum-identical before and after, and again after all Phase 3 traffic and a PostgreSQL crash recovery (below).

**Tests:** 101 passed, 0 failed, 0 skipped, 1 warning (Starlette/HTTPX test-client deprecation). Run in the API container with real PostgreSQL, Kafka and Redis (README command), and earlier twice more at 100 passed. The new suites are test_streaming 16 (real infrastructure) and test_streaming_unit 11. The real-infrastructure tests cover:
- broker-acknowledged publishing of v1 and v2 events with account keys;
- publisher crash after acknowledgement and before the mark: events republished, duplicates in Kafka, exactly one case each;
- three concurrent publishers: 60 events, each exactly once;
- case-consumer crash after the database commit and before the offset commit: one case each after redelivery;
- case provenance and the decision/simulated-action/disposition separation, with forged-merchant and tampered-decision events dead-lettered;
- reconciliation;
- Redis vs PostgreSQL parity with same-second and late events, and the current and same-second transactions excluded;
- explicit fallbacks: not initialized, watermark missing, pipeline behind, outside retention, Redis unreachable;
- Redis data loss and rebuild, including while publishing and consumption continue;
- idle partitions and a delayed worker;
- the regression test for idle partitions under traffic;
- atomic concurrent deduplication, the late-event retention policy and merchant-scoped keys;
- concurrent same-account transactions (no overcount; exactly one case each).

**Defects found and fixed during verification:**
1. `ensure_topic` rejected a just-created topic because its metadata lags briefly; it now waits, bounded.
2. Idle-partition watermarks advanced only on empty polls, so under steady traffic they stopped reporting and every Redis request fell back with `FEATURE_WATERMARK_MISSING` (868 of 2,803 in the first live replay). The check now runs at least once per second. Afterwards there were 0 such fallbacks, and a regression test was added.
3. Test-side race: a non-atomic key wipe raced the rebuild. Simulations now use an atomic FLUSHDB, and the docs state that rebuild detection assumes all-or-nothing data loss.

**Runs at a glance.** No Phase 3 commit exists yet. All runs used the Phase 3 working tree on top of commit `00e6b29`, before and after the idle-partition watermark fix (defect 2). Nothing else changed between them except tests and documentation.

| Run | Code | Sample | API settings | Outcome |
|---|---|---|---|---|
| Backlog catch-up | before fix 2 | all 20,206 existing outbox events | unchanged (no traffic) | complete; 364/364 cases; 0 duplicate publications |
| `replay-shadow-20261128T181547-878eba` | before fix 2 | 40 accounts selected (4,998 rows); **stopped early at 2,803 rows** because the host was overloaded; four service failures injected | model on, Redis shadow | 63/63 cases; 0 duplicates; parity 0 mismatches; 868 watermark-missing fallbacks exposed defect 2 |
| `replay-shadow-fix-20261128T190107-06250b` | after fix 2 | 10 accounts, 3-day window: 1,253 rows (1,175 history, 78 window); ran to completion; no failures injected | model on, Redis shadow | 5/5 cases; 0 watermark-missing; 1,136 pipeline-behind; parity 0 mismatches |

The full 4,998-row replay was **not** completed after the fix. The fixed-code evidence comes from the smaller run and from the regression test.

**Backlog catch-up (development database).** The first publisher start published all 20,206 historical outbox events (60 v1, 20,146 v2) in about 12 s:
- 0 pending, 0 errors, 0 republished rows.
- The topic held 20,206 messages with 20,206 distinct event IDs.
- The feature worker rebuilt Redis from PostgreSQL (20,206 rows, about 2.5 s).
- Both consumer groups reached lag 0 after about 135 s (about 150 messages/s with a synchronous commit per message).
- Cases: 364 expected = 364 actual; 0 missing, 0 duplicate, 0 merchant or decision mismatch; 0 dead letters.
- Consume-time feature parity: 1,854 compared, 0 mismatches. Another 8,176 were correctly `unusable`, outside retention because the rebuild loaded each replay account's newer rows.

**Live replay with real failures** (run `replay-shadow-20261128T181547-878eba`; model on, Redis shadow, synthetic dataset rows; stopped at 2,803 of 4,998 rows because the host was overloaded). During the run:
- the publisher was SIGKILLed and restarted;
- the case consumer was SIGKILLed and restarted;
- the Redis container was restarted, losing its data; the worker rebuilt 20,299 rows from PostgreSQL;
- the feature worker was SIGKILLed and restarted.

Afterwards:
- 2,803/2,803 events were published, with 0 pending and 0 event IDs published more than once. 111 rows needed a second attempt after deliveries failed while Kafka was unhealthy. The publisher kill evidently fell between batches, so the ack-then-crash duplicate path is proven by the integration test, not by this run.
- Cases: 63 expected = 63 actual, 0 duplicates, 0 missing. The consumer's record held exactly 2,803 entries; lag 0; 0 dead letters.
- All 2,803 decisions were scored from PostgreSQL; shadow failures never affected a decision.
- Feature parity: consume-time 2,803 compared with 0 mismatches. Request-time shadow results that were fresh: 732, all with 0 mismatch. The rest were stale:

  | Request-time shadow reason | Count |
  |---|---|
  | `FEATURE_PIPELINE_BEHIND` | 1,095 |
  | `FEATURE_WATERMARK_MISSING` (defect 2) | 868 |
  | `FEATURE_STORE_NOT_INITIALIZED` (Redis restart) | 76 |
  | `FEATURE_STORE_UNAVAILABLE` | 31 |
  | Shadow error | 1 |

**Replay with the watermark fix** (run `replay-shadow-fix-20261128T190107-06250b`; 10 accounts, 1,253 rows: 1,175 history and 78 window):
- 0 HTTP errors; all 1,253 scored from PostgreSQL; feature parity against offline computation 0 mismatches.
- 1,253 published, 0 pending, 0 duplicate publications; 5/5 cases; lag 0.
- Shadow: 117 fresh with 0 mismatches, 1,136 `FEATURE_PIPELINE_BEHIND`, 0 `FEATURE_WATERMARK_MISSING`.

Pipeline latency (commit → event):

| Step | p50 | p95 | p99 | max |
|---|---|---|---|---|
| Published | 177 ms | 485 ms | 1.05 s | 2.1 s |
| Features applied | 379 ms | 2.06 s | 3.82 s | 5.4 s |
| Case created (n = 5) | 251 ms | — | — | 327 ms |

The replay sent the same account's next transaction a median of 450 ms after the previous one, and 10% within 65 ms. So the Redis source correctly refused most of them. **Conclusion: Redis features match PostgreSQL whenever they are complete, but at this pipeline latency the Redis source would fall back for most back-to-back same-account traffic. Keep FEATURE_SOURCE=postgres.**

**Replay HTTP latency** (client-side, concurrency 1): window p50 19.5 ms, p95 31.6 ms, p99 38.5 ms (n = 78). History phase p50 71 ms, p99 1.1 s, max 3.7 s (n = 1,175), during heavy host contention. These are not comparable with the Phase 2 measurements, which were taken on a quiet machine.

**Infrastructure event:** at 18:46:14 UTC one PostgreSQL backend was terminated by signal 13 (broken pipe), and PostgreSQL performed automatic crash recovery (about 32 s). The cause was not determined from inside the containers; the host was saturated by unrelated workloads at the time. Pre-existing data was checksum-identical afterwards. Results from the test run that overlapped the crash were discarded and rerun.

**CI:** the workflow now starts PostgreSQL, Redis and Kafka service containers and sets TEST_KAFKA_BOOTSTRAP_SERVERS and TEST_REDIS_URL. Its Kafka configuration was checked locally with a throwaway broker (healthy after about 6 s; ensure_topic and a produce/consume round trip succeeded). The workflow itself has not run on GitHub yet.

## Verification completed

Phase 3 checkpoint run (2026-11-28, after the final rebuild):
- `docker compose exec api ruff check .`: all checks passed.
- Full suite with real PostgreSQL, Kafka and Redis: **101 passed, 0 failed, 0 skipped**, 1 warning (StarletteDeprecationWarning from the test client).
- API restored to rule-only scoring with `FEATURE_SOURCE=postgres` and no shadow (startup log: `No model bundle configured; decisions are rule-only`). Rule-demo simulator: 10 allow / 10 review / 10 block. With the streaming services running: 0 pending outbox events, and 452 cases = 452 qualifying transactions in the development database.
- Phase 1–2 evidence still applies: idempotency race tests, migration-002 preservation, byte-identical retraining, training/serving parity.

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

```sh
# Phase 3 (streaming)
docker compose run --rm api python -m app.database                     # migration 003
docker compose --profile streaming up -d --wait kafka redis
docker compose exec -e TEST_KAFKA_BOOTSTRAP_SERVERS=kafka:9092 -e TEST_REDIS_URL=redis://redis:6379/15 api python -c "import os, subprocess; from psycopg.conninfo import make_conninfo; env=dict(os.environ); env['TEST_DATABASE_URL']=make_conninfo(env['DATABASE_URL'], dbname='risklens_test'); subprocess.run(['pytest','-q','-rs'],env=env,check=True)"
docker compose --profile streaming up -d publisher case-consumer feature-worker
MODEL_BUNDLE_PATH=artifacts/models/fraud-txn-features-v1-61b6f9ff0483 FEATURE_SHADOW_SOURCE=redis docker compose up -d --wait api
docker compose --profile ml run --rm --no-deps trainer python -m scripts.replay_dataset --label shadow --accounts 10 --days 3
docker compose --profile ml run --rm --no-deps trainer python -m scripts.streaming_report --run-id <run_id printed by the replay>
docker compose up -d --wait api   # back to rule-only, PostgreSQL features, no shadow
```

Expected outcomes:
- Tests: 101 passed, 0 skipped.
- Report: `outbox.pending` 0; `cases.expected` = `cases.actual`, with `missing`, `duplicate_cases`, `merchant_mismatch` and `decision_mismatch` all 0; `kafka_topic.event_ids_published_more_than_once` 0 unless a publisher died between acknowledgement and marking; consumer lag 0 once idle; consume-time `consume_mismatch` 0.
- Expect many `FEATURE_PIPELINE_BEHIND` shadow results for back-to-back replay traffic.

Each replay writes `artifacts/replays/<run_id>/summary.json`. Repeat runs give identical decisions and features. Latency varies between runs.

## Pending work and limitations

1. **Same-account concurrency.** There is no per-account serialization. Concurrent or late-arriving same-account transactions are not visible to each other, so velocity features can undercount, never overcount. No strict velocity enforcement is claimed. Kafka partitioning orders produce operations, not event time.
2. **Redis feature source not enabled.** Parity is exact when features are complete, but at the measured pipeline latency (commit → applied p50 0.38 s, p95 2.1 s on a contended host) most back-to-back same-account requests would fall back. Improving this would need a faster publish trigger (for example LISTEN/NOTIFY), batched offset commits, or per-account ordering. Each would need to be measured before switching.
3. **Throughput.** Consumers commit offsets synchronously per message (about 150 messages/s observed). Correct, but slow for large backlogs.
4. **Rebuild assumptions.** Redis rebuild detection assumes all-or-nothing data loss (restart without persistence). Partial manual key deletion is not detected; use the rebuild command. Rebuild reads every transaction, which is fine at the current size (about 20,000 rows in about 3 s) and unmeasured beyond that.
5. **Kafka durability.** Single broker, no replication. Its data does not survive `docker compose down`. Recovery uses reconciliation and the rebuild, documented in docs/OPERATIONS.md.
6. **Anomaly model.** Isolation Forest stays in shadow mode until a redesigned signal is evaluated (Phase 2 finding).
7. **Latency.** The Phase 2 replay outliers (about 1 s and 2.15 s) and the Phase 3 history-phase tail (up to 3.7 s) were measured on a shared, overloaded VM and not investigated further. Not measured: performance on dedicated resources, under concurrency, or under load.
8. **PostgreSQL backend termination** (signal 13) under host saturation: the cause was not determined.
9. Data and model scope as before: synthetic single-generator data, assumed USD/UTC, uncalibrated probabilities.

No LangGraph agent, RAG index, React dashboard, telemetry stack or AWS deployment exists yet.

## Next action

Review Phase 3: ARCHITECTURE.md (Asynchronous processing, Consistency choices), the fallback reasons in API.md, and the measured Redis-source fallback rate. Streaming services can stay running or be stopped with `docker compose --profile streaming stop publisher case-consumer feature-worker kafka redis`. Phase 4 has not started.

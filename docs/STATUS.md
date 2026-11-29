# Current implementation status

Updated 2026-11-29.

## Current phase

Phases 1–4 are complete and committed (`932bae5`). Phase 5 (analyst dashboard) is implemented and verified locally (Phase 5 results below). It is not committed yet. Phases 6–8 have not started.

- **Phase 1–2:** transaction API, persistence, idempotency, synthetic-data models and API scoring. Isolation Forest stays in shadow mode. The API runs rules-only by default.
- **Phase 3:** Kafka publisher, review cases, Redis features. PostgreSQL remains the serving feature source; Redis serving is implemented but disabled.
- **Phase 4:** one LangGraph ReAct agent with four read-only tools, pgvector retrieval over a synthetic playbook corpus, merchant-scoped case and investigation APIs, and an atomic live-call token budget. Verified offline with fake providers. **Two live runs (2026-11-29); neither was marked complete** (run 1: truncated output; run 2: model-reported insufficient evidence). Run 2 verified the money handling and truncation recovery. The revised completion semantics have been tested **offline only**. See Phase 4 results.
- **Phase 5:** React + TypeScript analyst dashboard on the real API; dispositions with a transition table, optimistic concurrency, audit records and feedback events written atomically; evidence snapshots for citations. Sign-in is a local-development merchant key held in browser memory. **Analyst accounts and role authorization are not implemented.**
- Everything runs as a local Docker Compose development system. Nothing is deployed. All data are synthetic, and no result here is a real-world fraud-accuracy or model-quality claim.

**Phase 4 review summary (2026-11-29)**
- **Tests:** 174 passed, 0 failed, 1 intentionally skipped paid live test, 0 warnings; ruff clean. These ran in a local replica of the CI job, because GitHub CI has not run the updated workflow yet.
- **Live runs:** two live investigations ran; **neither ended complete**.
  - Live run 2 demonstrated correct money handling and recovery from a truncated final output.
  - The latest completion semantics were verified **offline only**.
- **Retrieval:** lexical hashed vectors, not semantic embeddings. Guidance retrieval was **not exercised in either live run**.
- **Limits of the checks:** the keyword, novelty, money and required-evidence checks are limited deterministic safeguards. They are not proof that every generated claim is correct.
- **Future live tests:** rebuild the `live-investigation-test` image first (docs/OPERATIONS.md).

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

## Phase 5 results (2026-11-29)

**What was built.**
- `dashboard/`: React 19.3.1, react-router-dom 7.18.7, TypeScript 6.0.3, Vite 8.4.0, Vitest 5.1.2, ESLint 10.16.0, Playwright 1.65.1, verified on Node 24.18.0. TypeScript 7 was not used because typescript-eslint 8.74 supports TypeScript < 6.1.
- Views: overview, transactions, case queue, case detail, API status. Filters, sort and page are in the URL, so opening a case and going back keeps them.
- Backend additions (all merchant-scoped; docs/API.md): `GET /v1/whoami`, `/v1/overview`, `/v1/transaction-summaries`, `/v1/cases` filters/sort/`X-Total-Count`, `/v1/cases/{id}/evidence`, `/history`, `/investigations`, `/questions`, `/jobs/{job_id}/evidence`, and `POST /v1/cases/{id}/disposition`.
- Migration 006: `escalated` case status, `closed_at` (with a consistency constraint), a merchant/created index, and `investigation_jobs.evidence_snapshot`. Migrations 001–005 are unchanged.
- `case.disposition_changed` events go to their own topic, `risklens.case-feedback`. The decision-path outbox reads (Redis pipeline check, evidence tools) now filter on `event_type = 'transaction.decided'`.
- Not changed: decision rules, API scoring configuration (rules-only by default), PostgreSQL as the serving feature source, Isolation Forest shadow mode, investigation providers (fake/disabled by default).

**Authentication decision.** The Phase 5 specification asks for analyst authentication and merchant/role authorization. What exists is a documented local-development approach: the analyst pastes a merchant API key, which lives only in React state (never in localStorage, sessionStorage, cookies or the bundle; a reload signs out). Audit records name the actor as `merchant_api_key` with `individual_identity: null`. Analyst accounts and roles remain open.

**Problems found and fixed during verification.**
- *Double-click race.* The investigation and disposition guards read React state, so two clicks in the same tick both passed. They now use a ref; a component test fails with the old guard and passes with the new one. The backend was already idempotent for investigations, and a duplicate disposition would have received a 409.
- *Page remount on refresh.* Refreshing a case after a finished job or a disposition replaced the whole page with a loading state. A reload now keeps the previous data until the new data arrives, and disposition buttons are disabled while the case reloads (the shown version may be stale).
- *Test teardown on a fresh database.* `tests/test_dashboard_api.py` deleted from LangGraph checkpoint tables that do not exist until a checkpointer has run. On a fresh CI database this aborted the teardown, left pending outbox rows and broke a later streaming test. It now skips missing tables.
- *UI clarity.* Pattern indicators showed decision badges ("Review"/"No action"); they now read "Triggered"/"Not triggered". Narrow tables now scroll sideways instead of wrapping dates over four lines, and the first column links to the case.

**Verification.**
- Frontend: `npm run typecheck` passed, `npm run lint` 0 problems, `npm test` **24 passed**, `npm run build` passed (JS 300,521 bytes). The CI dashboard job was replicated in a clean copy with `npm ci`; it passed.
- Bundle scan: no localStorage, sessionStorage, cookie or IndexedDB use; none of the configured merchant keys and no credential variable names appear in the built files.
- Backend, in a local replica of the CI job (fresh pgvector PostgreSQL, Kafka 4.1.1, Redis 8.2.3): `ruff check .` clean; **186 passed, 1 skipped** (the intentionally disabled paid live test), 0 warnings, 200 s. One earlier full run during this phase had 2 failures and 4 setup errors, all in Phase 3 Redis/Kafka timing tests (Kafka timeouts, a Redis read before the last event was applied). That run coincided with an unrelated container using about 7.7 CPUs of the shared Docker VM. The identical code then passed in full, but that cause is inferred from the timing and was not proven.
- End-to-end (`scripts/dashboard_e2e.sh`; Playwright, Chromium; isolated API container against `risklens_test` with two freshly generated merchants, the fake worker and Vite): **3 passed**. Covered:
  - overview totals equal the API's counts; transactions view (allowed rows have no case; a review row opens its case and the back link returns to the same filter);
  - queue filter preserved across opening a case; USD 1,000.00 from 100000 minor units; unscored model fields shown as "Unavailable";
  - two clicks in the same tick send **one** start request, and the API lists exactly one job; the fake run completes and is labelled "not a model investigation"; a cited evidence item opens from the stored snapshot; a case question completes;
  - Confirm fraud (version 2), then an escalation through the API (version 3), then False positive in the stale page: a conflict message ("now version 3; you saw version 2"), nothing overwritten; "Load latest" shows Escalated + Confirmed fraud; the audit history shows both `case.disposition_changed` records;
  - a real `PROVIDER_DISABLED` failure is rendered as failed with its reason;
  - merchant B cannot open merchant A's case (shown as not found).
  The script removes its containers and the generated merchants' rows on exit.
- Real development data, read-only (no dispositions, investigations or seeding): signed in as demo-merchant-a; overview 244 transactions (74 allow / 90 review / 80 block), 170 open unlabeled cases, 1 failed investigation; queue, case detail and narrow queue rendered; browser storage empty after sign-in; reload returns to sign-in; 0 console errors.
- Screens inspected at 1366 px and 390 px (overview, transactions, queue, case detail, investigation, disposition conflict).
- Development database: checksums of all 24,295 transactions, 452 cases, 2 investigation jobs and the development database's live-token ledger (0/0; never charged) were identical before migration 006 and after all Phase 5 work. The API was rebuilt and recreated with `MODEL_BUNDLE_PATH` empty, `FEATURE_SOURCE=postgres` and no shadow source.
- No OpenAI call was made in Phase 5.

**Limitations.**
1. No analyst accounts, roles or individual attribution (see the authentication decision). Not suitable beyond local development.
2. Polling, not SSE. Other analysts' changes appear on reload; concurrent edits are detected on save (409), not pushed live.
3. No consumer reads `risklens.case-feedback` yet; the events are input for Phase 6 evaluation.
4. Offset pagination: rows can shift between pages while new decisions arrive.
5. Jobs that finished before migration 006 have no evidence snapshot; their citations show an explanatory note instead.
6. The browser journey used the fake provider only. Rendering of a live-model run is covered by component tests, not by a browser run.
7. Chromium only; no formal accessibility audit; not measured with large data volumes. The dashboard runs from the Vite dev or preview server; there is no production hosting, TLS or CSP yet.
8. GitHub Actions has not run the updated workflow; the CI jobs were replicated locally.

## Phase 5 walkthrough cleanup (2026-11-29)

A manual walkthrough of the dashboard on the development data found the issues below. Each fix was verified as listed.

**Stale investigation worker (E).**
- *Finding.* A fake investigation (job `af7de702`, case `4818d20f`) ran with `react-agent-v1` / `investigation-prompt-v1` and the old `amount_far_above_account_median` indicator. Cause: the `investigation-worker` image was built 2026-11-28 20:07 UTC from early Phase 4 code. Compose builds one image per service, and rebuilding the API never rebuilt the worker. The job was new (created 2026-11-29 19:56 UTC through the v3 API, so its idempotency key names v3) and its recorded versions were accurate: the worker really ran v1. No configuration overrides versions.
- *Fix.* The API now records each job's `requested_versions` (agent, prompt, tool schema; migration 007). Workers claim only jobs requested for their own versions; older jobs are matched by the versions in their idempotency key. An incompatible worker leaves the job queued (no attempt used, so no retry loop) and logs one warning per job naming both version sets. The job view reports requested versions, and the dashboard warns when a finished job ran with different versions.
- *Preserved.* Job `af7de702`, its key and result, and the older v1 job `2c055731` are unchanged (checksums below). Re-requesting an investigation for case `4818d20f` still returns `af7de702`, as idempotency requires; the dashboard now labels it "did not use the versions it was requested for".
- *Regression tests* (`tests/test_investigation.py`): a worker running v1 versions leaves a v3-requested job queued with 0 attempts and logs once, after which a compatible worker completes it; a pre-migration job whose key names v1 is not claimed by the current worker and reports `requested_versions_recorded: false`. Both tests fail against the old `claim`, which had no version filter.
- *Docs.* README and OPERATIONS now say that rebuilding the API does not rebuild other service images, and the startup and upgrade commands rebuild all RiskLens services (`--build` on the worker). Correction: an earlier report in this session said `--build` had been added to the README worker command; that edit had not been made and is made now.
- All five RiskLens service images (api, investigation-worker, publisher, case-consumer, feature-worker) were rebuilt from the same source. The API (rules-only, `FEATURE_SOURCE=postgres`, no shadow) and the worker (`INVESTIGATION_PROVIDER=fake`) were recreated and report identical execution versions. Streaming services remain stopped. The `trainer` and `live-investigation-test` images were not rebuilt.

**Overview metrics (B).** Every card is filtered on `transactions.created_at`, including cases and investigation jobs, which are counted by their transaction's decision time, not by job time. This was the documented behavior, kept and now stated plainly on the page (`range.basis`). Investigation jobs are broken down by the provider that actually ran them: fake provider, live model, or no provider reached. The page says fake completions do not show a successful live-model investigation, and that job counts can differ from the queue's latest-investigation filter.

**Evidence semantics (C).**
- Indicators whose input is missing now show "Not evaluated" with the reason (no model score; no decision-time features; no prior transactions in the window), instead of "Not triggered". A model score of 0 is still a real score (unit-tested).
- *Same-second history row.* Case `96448543` showed a history row at the case's second. At full precision it occurred at 19:12:04.148 and the case at 19:12:04.508 (0.360 s later), and it was stored before the decision. The history tool's contract is "strictly before the case's `occurred_at`" at full precision. The model-feature contract uses whole seconds and excludes same-second rows. They are deliberately different, so this is not a violation. The dashboard now shows such rows with milliseconds and a "Same second as case" badge explaining that the row was not counted in the model's features.
- Decision-time snapshots and history retrieved later stay separately labelled.

**Audit notes (D).** The walkthrough's synthetic note was saved: audit record 24311 (case `4818d20f`, `false_positive`) holds "UI test on synthetic data: treating this purchase as legitimate." The two `close` records have empty notes, shown as "No note"; nothing was backfilled. The audit history now shows each change's transition, the note (as text; an HTML-looking note is unit- and browser-tested to render literally) and the attribution "merchant API key (merchant); no individual analyst recorded". The three `case.disposition_changed` feedback events are still pending in the outbox because the publisher is not running.

**Labels and readability (A).** "Review cases" is now "Total cases", and case links read "View case" with status badges outside the link. Citations show readable labels ("Original decision", "History: transaction 1a2b3c4d", "Indicator: …") with the full ID in the tooltip and inspector. Evidence shows common fields readably, with the exact saved JSON under "Raw JSON". Column names and the long validation explanation moved into expandable details.

**Harness isolation.** Vite 8 refuses a second dev server that shares a project's cache directory, which blocked the e2e script while the walkthrough's own dashboard was running. A first fix (`--bypass-lock`) was replaced by real isolation in `scripts/dashboard_e2e.sh`. Vite runs with a private cache directory (`RISKLENS_VITE_CACHE_DIR`, so no shared lock or dependency cache) on its own port (5199; API 8001). The script refuses to start if either port accepts connections, puts logs, Playwright output and screenshots in a temporary directory, uses per-run container names, and stops only its own Vite process (started directly, not through `npx`). Verified with a developer dev server running on 5174: 3 passed, and that server's process, responses and `node_modules/.vite` contents were unchanged. Pointing the script at port 5174 stopped it before anything started (exit 2).

**Verification.**
- Frontend: typecheck passed, lint 0 problems, **35 tests passed** (11 new: evidence labels, indicator states incl. zero score, millisecond timestamps, same-second row, audit note text-safety and attribution, missing note, version-mismatch warning, Overview basis and provider split), build passed.
- Backend focused: `tests/test_dashboard_api.py` 12 passed; selected investigation tests (incl. the two new compatibility tests) 7 passed.
- Backend full, in the local CI replica (fresh pgvector PostgreSQL, Kafka, Redis): `ruff check .` clean; **189 passed, 1 skipped** (the intentionally disabled paid live test), 0 warnings, 197 s. The two compatibility tests were also run with the version filter disabled (a test-only plugin restoring the old claim): both fail, confirming they detect the bug.
- End-to-end (`scripts/dashboard_e2e.sh`, fake provider): **3 passed**. Added checks: requested and executed versions match and are recorded; citations show readable labels with the full ID in the tooltip and dialog; raw JSON opens; a disposition note containing HTML is saved exactly and rendered as text; attribution and "No note" appear.
- Development data, read-only browser check (no non-GET requests, 0 console errors): Overview basis and provider table; case `96448543` shows the same-second badge and "Not evaluated" for the model-score and velocity indicators; case `4818d20f` shows the saved note and the v1 mismatch warning. Desktop and 390 px inspected.
- Development database before and after migration 007 and all rebuilds: identical checksums for 24,295 transactions, 452 cases, 5 investigation jobs (status, reason, versions, result and idempotency key), 24,312 audit records, and the development database's live-token ledger (0/0; never charged). No OpenAI call was made.

**Budget ledgers (clarified 2026-11-29).** There are two separate ledgers, one per database:
- `risklens` (development): 0 reserved / 0 charged. No live call has ever run against it; this is the "0/0" above.
- `risklens_test`: 0 reserved / **38,851 charged**, last updated 2026-11-29 07:40 UTC (live run 2), unchanged since. This is the Phase 4 live-test accounting (22,384 + 16,467; 46,149 of the 85,000 budget remaining). It was neither reset nor reconstructed.
- The per-call `provider_calls` rows and the two live jobs no longer exist in `risklens_test`: the live test runs inside the shared test fixture, whose teardown deletes its merchants' jobs and provider calls. The run details survive in the two git-ignored reports in `artifacts/live-runs/` (their ledger snapshots read 22,384 and 38,851 charged), and the aggregate survives in the ledger row.
- *Risk.* The budget tests' `budget_row` fixture zeroes the singleton `risklens_test` ledger for each test and restores it afterwards. Focused Phase 5 runs included those tests against `risklens_test`, and the ledger still reads 38,851. A test process killed mid-test could leave it at zero, however. Full-suite runs in this phase used the disposable CI replica, not `risklens_test`. Not changed in Phase 5.

**Still open (Phase 5 limitations).**
1. **Individual analyst accounts and roles are pending.** Sign-in is a local-development merchant API key held in browser memory; actions are attributed to the merchant key, never to a person.
2. **Incompatible jobs wait for a matching worker.** A job requested for versions no running worker has stays queued indefinitely, without retries. The dashboard stops polling after its timeout and names the versions it is waiting for; the worker logs a warning.
3. **Legacy question jobs lack version checks.** Question jobs created before migration 007 have no requested versions (their idempotency keys do not name versions), so any worker may run them. None are waiting.
4. **Feedback events await the stopped publisher.** The three `case.disposition_changed` events from the walkthrough are pending in the outbox because the publisher is not running, and nothing consumes `risklens.case-feedback` yet.
5. **Earlier streaming timing failures remain unexplained.** One full run had 2 failures and 4 setup errors in Phase 3 Redis/Kafka timing tests during heavy host load. Later runs passed, but the cause was not demonstrated.
6. **Both historical live investigations ended incomplete** (Phase 4: run 1 truncated output, run 2 model-reported insufficient evidence). Phase 5 used only fake and disabled providers; retrieval is still lexical (hashed word vectors), and fake-provider results say nothing about live-model quality.

## Phase 4 results (2026-11-28)

**Database change.**
- `db/Dockerfile` builds `postgres:16-bookworm` (the same local base image) plus `postgresql-16-pgvector 0.8.7`. PostgreSQL stays 16.16 and glibc 2.36 is identical.
- The `db` container was recreated on the existing `risklens_postgres_data` volume (created 2026-11-28T05:56:09Z, unchanged).
- A full `pg_dump` backup was taken first, in git-ignored `data/backups/`.
- Checksums of the 24,295 transactions, outbox events and audit records and the 452 cases were identical before the image swap, after it, and after migration 004.

**Retrieval.**
- Corpus: 6 synthetic playbooks (CC0, `synthetic: true`), giving 21 chunks with `headings-v1` chunking.
- Index: `hash:feature-hash-v1:384:headings-v1`, a deterministic lexical baseline, **not** a semantic embedding model.
- Ingestion is repeatable (a second run adds 0 documents, chunks or embeddings), and changed content under an existing version is refused.
- Different embedding configurations get separate indexes. Vectors of the wrong dimension are rejected by database constraints.
- On 14 author-labeled queries: recall@3 = 1.00, recall@1 = 0.93, MRR = 0.95. **Caveat:** the queries and the corpus were written by the same author with overlapping vocabulary, which favours a lexical embedder. This is a sanity check, not evidence of retrieval quality.

**What retrieval uses today:** only pgvector cosine similarity over `feature-hash-v1` vectors, which are signed hashes of words and word pairs. That is **lexical matching expressed as vectors**. No semantic embedding model and no hybrid search are used. OpenAI embeddings are configurable but have not been run.

**Live-call budget (reviewed and fixed 2026-11-29).** The first version only compared tokens already spent with the limit. It did not account for the next request's possible size, it let concurrent jobs pass the same check, and it recorded 0 tokens for timeouts. It now:
- reserves, atomically under a row lock, an upper bound before **every** live request including retries (input bytes × 1.10 + overhead + `max_completion_tokens`, which also caps reasoning tokens);
- settles the reservation to the reported usage;
- charges the **full** reservation for ambiguous failures (timeout, connection, 5xx, unexpected, missing usage), and 0 for definitive refusals (429, 401, 400);
- keeps unsettled reservations from crashed workers counted. They are stored in PostgreSQL, so accounting survives restarts.

Migration `005_live_budget.sql` adds the ledger. Five focused tests cover:
- the reservation as an upper bound, with settlement to actual usage;
- refusal before sending when the bound would exceed the budget;
- retries and ambiguous/definitive charging;
- 8 concurrent reservations against a 1,000-token budget (exactly 3 succeed);
- unsettled reservations surviving a worker restart, with `settle-stale` charging and never freeing.

Measured reservations for one five-request investigation (computed from a stored run's checkpoint): 7,594 / 10,316 / 18,343 / 21,948 / 24,999 tokens. **A 60,000-token budget covers about one investigation.** The earlier "3–4 investigations, about $0.10" estimate was wrong and is corrected in docs/OPERATIONS.md: maximum spend ≤ budget × max(input, output price per token).

**pgvector versions now match.** Local Compose builds `postgres:16-bookworm` + `postgresql-16-pgvector 0.8.7`. CI now uses `pgvector/pgvector:0.8.7-pg16-bookworm`, which was checked to contain PostgreSQL 16.16 and pgvector 0.8.7, the same as local. The PostgreSQL data volume and the pre-change backup are unchanged.

**Full regression suite (2026-11-29, before the live-test fixes).** Phases 1–4 with real PostgreSQL + pgvector, Kafka and Redis; ruff clean in both runs; **147 passed, 0 failed, 1 skipped, 0 warnings** in each:
1. **Local replica of the GitHub Actions job:** the CI images and settings for PostgreSQL (pgvector 0.8.7), Redis 8.2.3 and Kafka 4.1.1, all on `localhost` in one network namespace. Fresh databases, no `.env` files, `INVESTIGATION_PROVIDER=fake`. 189 s.
2. **Local Compose stack:** the dev PostgreSQL container's `risklens_test` database, Compose Kafka and Redis. 194 s.

The single skip is `test_live_openai_investigation_on_synthetic_case`, which is intentionally disabled unless `RUN_LIVE_OPENAI_TESTS=1` (paid). The earlier Starlette/HTTPX test-client deprecation warning is gone: Starlette now uses the `httpx2` package that the Phase 4 dependencies install.

The suite covers:
- agent-selected tool sequence and termination;
- decision-time vs retrieved-now evidence;
- idempotent start under concurrency;
- cross-merchant and out-of-scope access, in the API and inside tools;
- injected instructions in retrieved text;
- invalid arguments and references; malformed output;
- timeouts and rate limits; retry exhaustion;
- round, token, time and tool-call budgets, and the live budget;
- worker crash and resume from checkpoint; lease fencing; concurrent claims; the attempt limit;
- scoring continuing during provider failure;
- bounded, idempotent case questions.

These show the mechanics and safeguards work. **They are not evidence of real model quality.**

**GitHub CI has not run** the updated workflow; only the local replica above has.

**Development database:** migrations 004 and 005 applied. Checksums of the 24,295 transactions, outbox events and non-investigation audit records, and of the 452 cases, are identical to the pre-Phase-4 snapshot. The live budget ledger is at 0 charged and 0 reserved.

**End to end** (Compose API and worker, development database):
- With the default `INVESTIGATION_PROVIDER=disabled`: 202 queued, a repeat returned 200 with the same job, and the job failed `PROVIDER_DISABLED` with instructions.
- With `INVESTIGATION_PROVIDER=fake` on a model-scored replay case: completed in 5 rounds, with 4 tool calls and 3 validated references.

**Live investigation (2026-11-29): one run, result `incomplete / INVALID_FINAL_OUTPUT`.**

Setup:
- Model `gpt-5.4-mini-2026-03-17` through `docker compose --profile live-test run --rm live-investigation-test`.
- Synthetic case in `risklens_test`: a USD 1,000.00 `travel` transaction (rule review), with three prior USD 25.00–25.02 `retail` transactions; rules-only, so no model score and no decision-time features.
- `.env.openai` is git-ignored and untracked, with mode 600. Contents were not displayed, and the API container does not hold the key.

Usage:

| Measure | Value |
|---|---|
| Rounds | 6 |
| Provider calls | 6, no retries |
| Tool calls | 3: `get_transaction_evidence`, `inspect_fraud_patterns`, `get_account_history`, all successful; the model did not use `retrieve_guidance` |
| Repairs | 2 |
| Tokens (reported by the API) | 18,641 input + 3,743 output = **22,384**; 0 reasoning tokens reported |
| Estimated cost | **$0.0308** at the configured $0.75 / $4.50 per 1M input/output tokens (an estimate, not a bill) |
| Elapsed | 16.5 s (agent), 17.8 s for the test |
| Budget | test-database ledger 0 reserved / 22,384 charged; **37,616 of 60,000 remaining**; development-database ledger untouched (0/0) |

Per-call reservations were 7,594–25,115 tokens and every call was settled. The full report, with synthetic data only, is saved in the git-ignored `artifacts/live-runs/2026-11-29-gpt-5.4-mini-investigation.json`.

**Why it was incomplete.** All three `submit_findings` attempts used exactly the 1,200-token per-call output cap and were cut off mid-JSON ("Unterminated string" at about 3.3–3.7k characters). The repair feedback reported only the JSON error, not that the output had hit a length limit, so the model resubmitted at the same length. After two repairs the run ended incomplete, as designed.

**Claim review of the rejected draft** (never accepted):
- Two numeric claims were **wrong by 100×**. "USD 100,000" was actually USD 1,000.00 (`amount_minor` 100000), and "around USD 2,500 each" was actually USD 25.00–25.02. The model read minor units as dollars.
- "Exceeding the review threshold" is imprecise: the rule is "at or above", and the threshold value is not in the evidence.
- Supported claims: no model score or decision-time features; the amount is far above the 30-day median (ratio correct); travel is new for the account; the amount threshold is the only rule triggered; decision-time vs retrieved-now labeling; legitimate explanations and recommended checks.
- Every cited evidence ID existed. That shows reference validation does not catch misread values.

**The live run did not exercise retrieval.** The model never called `retrieve_guidance`, so no playbook text was retrieved or used.

**Live-test fixes applied offline (2026-11-29).** No paid calls were made, and the failed run's report and ledger usage (22,384 charged in `risklens_test`) are preserved. Versions bumped: `tools-v2`, `investigation-prompt-v2`, `react-agent-v2`. New jobs get new dedup keys; old job records are unchanged.
1. **Money.** `amount_minor` stays authoritative.
   - Every monetary value in tool output (transaction amounts, history rows, history totals per currency, the exact median, rule thresholds) now also has `amount_major` and `currency`.
   - `amount_major` is computed with Decimal and the ISO 4217 number of decimal places (USD 2, JPY 0, KWD 3, …); no floats are used. Unknown currencies get no major value and a note.
   - History totals are grouped by currency; they used to be summed across currencies.
   - The prompt tells the model to write `amount_major` with the currency code and never present `amount_minor` as a major-unit amount.
   - Regression tests: 100000 USD → `"1000.00"`, 2500 → `"25.00"`, plus JPY, KWD, half-minor-unit medians, unknown currency and float rejection.
2. **Truncation.**
   - A provider-reported `finish_reason = "length"` is now detected separately (`OUTPUT_TRUNCATED`) from ordinary invalid JSON (`INVALID_FINAL_OUTPUT`).
   - The repair message states the 1,200-token limit and asks for a compact result (summary ≤ 600 characters, ≤ 3 items per list, every required field kept). The 1,200-token cap is unchanged.
   - Scripted tests cover truncation then a successful repair, repeated truncation ending incomplete, and invalid JSON not being misreported as truncation.
3. **Evidence accuracy.**
   - Decision evidence and pattern indicators describe amount rules as "at or above" their threshold.
   - Final submissions are rejected (`UNSUPPORTED_MONEY_AMOUNTS` after repairs) when any money mention in the text does not equal an `amount_major` value returned by a tool.
   - A fixture built from the failed live draft confirms that "USD 100,000" and "USD 2,500" are flagged, while "USD 1000.00" and "USD 25.00" pass.
   - Limitation: this checks money amounts only. It does not establish that other statements are correct; a false statement without money passes, which a test documents.
4. **Guidance is optional** under the current design; the model chooses its tools. Validation records `guidance_retrieved`, with a note when none was retrieved. A submission that mentions playbooks or guidance without retrieved document evidence is rejected (`UNRETRIEVED_GUIDANCE_CLAIM`).

**Verification after the fixes:**
- Targeted tests (money, providers, RAG, investigation): 66 passed, 1 skipped.
- Full regression suite in the local CI replica (PostgreSQL 16.16 + pgvector 0.8.7, Kafka 4.1.1, Redis 8.2.3, fresh databases): **ruff clean; 167 passed, 0 failed, 1 skipped (the paid live test), 0 warnings**.

**Proposed second-run budget.** Not applied; your decision. Measured on the new code with an in-memory recorder (no ledger writes), a complete fake-provider investigation using all four tools reserves 8,169 / 10,846 / 12,990 / 16,937 / 19,988 tokens per request. Applying the same reservation formula to the live run's observed sizes:

| Path | Requests | Estimated peak need (charged so far + next reservation) |
|---|---|---|
| Compact submission accepted first time | 5 | about 30,000 |
| One truncation repair | 6 | about 41,000 |
| Maximum repairs (2) | 7 | about 54,000 |

- With the current **37,616 remaining**, only the first path fits. A truncation repair would be refused safely (`LIVE_TOKEN_BUDGET_EXHAUSTED`) before its request was sent.
- **Recommendation:** raise `INVESTIGATION_LIVE_TOKEN_BUDGET` from 60,000 to **85,000**, which leaves 62,616 remaining and covers the maximum-repair path with about 8,000 tokens of margin.
- Maximum additional spend is 62,616 tokens × $4.50 per 1M (the higher price) ≈ **$0.28**. A completed run should use roughly 15,000–25,000 tokens (≈ $0.02–0.04; the first run used 22,384 tokens, ≈ $0.031).
- These are estimates: live message sizes depend on the model's wording.

**Second live investigation (2026-11-29, after the fixes): `incomplete / MODEL_REPORTED_INSUFFICIENT_EVIDENCE`.**

Run: one authorized run of `live-investigation-test`, with the cumulative budget raised to 85,000 and the earlier 22,384-token charge preserved. The image was rebuilt first and checked to contain `tools-v2`, `investigation-prompt-v2` and `react-agent-v2`. Same synthetic case shape as run 1 (a USD 1000.00 `travel` review, three prior USD `retail` transactions).

| Measure | Value |
|---|---|
| Model | `gpt-5.4-mini-2026-03-17` |
| Rounds | 5 |
| Tool calls | 3 (transaction evidence, fraud patterns, account history) |
| Guidance retrieved | **No** (`guidance_retrieved: false`, and no playbook claims in the text) |
| Truncation / repair | **Yes**: the first submission stopped at the 1,200-token cap (`OUTPUT_TRUNCATED`); the length-specific repair produced a compact submission (914 output tokens) that was accepted |
| Tokens (reported) | 14,213 input + 2,254 output = **16,467**; 0 reasoning tokens |
| Estimated cost | **$0.0208** at $0.75 / $4.50 per 1M (an estimate, not a bill) |
| Elapsed | 10.5 s (agent), 11.6 s for the test |
| Ledger (`risklens_test`) | 38,851 charged (22,384 + 16,467), 0 reserved, **46,149 of 85,000 remaining**; the peak need was 32,216 |

Validation passed: schema, case ID, 7 references returned by tools, 1 money mention matching evidence, decision evidence retrieved. The report is saved in `artifacts/live-runs/2026-11-29-run2-gpt-5.4-mini-investigation.json` (git-ignored, synthetic data only).

**Claim review against the evidence data** (not just citation IDs):
- **Correct:**
  - "USD 1000.00 travel purchase" (100000 minor units).
  - "met the review threshold", which matches the "at or above" rule: the amount equals the USD 1000.00 threshold.
  - "far above the 30-day median" (USD 1000.00 vs USD 25.01).
  - "travel is a new category in the retrieved history".
  - The model was unavailable (`MODEL_NOT_CONFIGURED`) and decision-time features were not recorded.
  - The review was threshold-based.
  - Missing information and limitations; historical amounts were not misattributed.
- **Minor overreach:** "planned travel can be a large **first-time** spend". Only 30 days of history were checked.
- No claim of guidance retrieval.

**Why it was incomplete.** The model chose `outcome: "insufficient_evidence"` because the evidence was "not enough to conclude fraud". The prompt and schema do not distinguish "the investigation could not gather the available evidence" (insufficient evidence) from "the gathered evidence does not establish fraud", which is a normal complete result for analyst review.

No further paid call was made.

**Outcome-semantics fix (applied offline, 2026-11-29; not yet run live).** Versions bumped: `investigation-prompt-v3`, `react-agent-v3`, `tools-v3`, plus a new result schema `investigation-result-v2`. Existing job records and both live-run reports are preserved, and the ledger is unchanged (38,851 charged in `risklens_test`).

- **Completion means workflow completion, not fraud certainty.**
  - `complete` means the required evidence was retrieved and summarized, with limitations and unresolved questions recorded.
  - `insufficient_evidence` means required evidence was unavailable or unusable.
  - Conflicts go in a new optional `conflicting_evidence` list (each item cites at least two evidence IDs) and are compatible with completion.
  - No fraud verdict is ever required.
- **Required evidence per request is checked in application code** against the evidence IDs the tools returned:

  | Request | Required evidence |
  |---|---|
  | Investigation | decision, request, history |
  | `explain_decision` | decision, request |
  | `account_activity` | decision, request, history |
  | `pattern_check` | decision, request, patterns |
  | `guidance` | decision, request, guidance |

  - Guidance stays optional except for the guidance intent.
  - A `complete` claim without the required evidence is rejected and repaired, then ends `REQUIRED_EVIDENCE_MISSING`.
  - An `insufficient_evidence` claim while the required evidence is present is rejected with the definition, then ends `MODEL_REPORTED_INSUFFICIENT_EVIDENCE`.
- **History wording.**
  - The indicators were renamed `category_not_seen_in_window` and `amount_far_above_window_median`, each with a scope note saying activity before the 30-day window is unknown.
  - Legitimate explanations are phrased as possibilities ("Possibly …", "may").
  - "First-time", "first-ever", "never before" and "new to the account" wording is rejected (`UNSUPPORTED_NOVELTY_CLAIM`).
- **Guidance-claim check narrowed.** A sentence stating that guidance was *not* retrieved or was unavailable is allowed, and `missing_information` and `limitations` are exempt. Only positive references without retrieved documents are rejected. A new test found that the earlier check rejected an honest "Guidance could not be retrieved" answer.
- **New offline tests**, all scripted-provider:
  - evidence gathered with fraud uncertain → complete;
  - insufficiency claimed while evidence is present → corrected to complete, or incomplete if the model insists;
  - required guidance unavailable (an index that was never ingested) → incomplete `INSUFFICIENT_EVIDENCE`, naming the tool that reported the error;
  - conflicting evidence summarized → complete;
  - completion claimed without required evidence → `REQUIRED_EVIDENCE_MISSING`;
  - a novelty claim beyond the window → rejected, then accepted when scoped;
  - window-scoped indicators with possibility-phrased explanations;
  - an honest statement that no guidance was retrieved → allowed.
- **Verification:**
  - Focused tests (money, providers, RAG, investigation): 73 passed, 1 skipped.
  - Full regression suite in the local CI replica (PostgreSQL 16.16 + pgvector 0.8.7, Kafka 4.1.1, Redis 8.2.3, fresh databases): **ruff clean; 174 passed, 0 failed, 1 skipped (the paid live test), 0 warnings**.

**Phase 4 limitations**
- Two live runs, one model, one synthetic case shape; **neither was marked complete**. Run 1 was truncated and misread minor units. Run 2 had correct money and threshold wording and recovered from truncation, but ended incomplete because the outcome definition was ambiguous. The outcome-semantics fix has been tested offline only. Retrieval has not been exercised live. Real answer quality is not established.
- Required-evidence, money, novelty and guidance checks are deterministic safeguards. They do not establish that claims are correct in general.
- Retrieval is lexical; the 14-query check is small and self-authored.
- Pattern indicators use demonstration thresholds.
- The investigation dedup key is per case and agent/prompt version, so rerunning with a different model needs a version change or deliberate job deletion.
- Questions run the same bounded agent with an intent-restricted toolset; there is no conversational memory between questions.
- Budget reservations are conservative upper bounds (several times actual usage for large inputs), so a small budget can refuse a request that would actually have fit.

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

Phase 5 (2026-11-29): see Phase 5 results and the walkthrough cleanup above.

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
# Phase 5 (dashboard)
docker compose build api && docker compose run --rm api python -m app.database && docker compose up -d --wait api
cd dashboard && npm ci && npm run typecheck && npm run lint && npm test && npm run build
npx playwright install chromium && cd .. && ./scripts/dashboard_e2e.sh
cd dashboard && npm run dev                 # then open http://127.0.0.1:5173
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

10. Phase 5 limitations are listed under Phase 5 results (analyst identity and roles above all).

No evaluation benchmark, telemetry stack or AWS deployment exists yet.

## Next action

Review Phase 5 (dashboard and docs), then decide on analyst authentication and roles before any shared use. Any further live investigation still needs your explicit authorization and a rebuild of the `live-investigation-test` image.

Earlier note (Phase 4):

Review the outcome-semantics fix. Any further live run needs your explicit authorization (46,149 of the 85,000-token budget remain) and a rebuild of the `live-investigation-test` image first, so it contains the v3 code. Phase 5 has not started.

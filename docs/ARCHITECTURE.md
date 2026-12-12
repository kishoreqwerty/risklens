# System architecture

## Fast decision path

Simulator or later Plaid adapter → FastAPI → feature lookup → rule/model decision policy → PostgreSQL transaction.

The PostgreSQL transaction writes the transaction, decision, audit record, and outbox event together. A repeated merchant/idempotency-key pair returns its stored decision. Reusing that key with another normalized payload returns 409. External IDs are also unique per merchant. A concurrent identical request can lose the race on the external-ID constraint instead of the idempotency key; the API then re-reads by idempotency key and replays the committed decision.

## Model scoring (Phase 2)

At startup each API process loads one configured model bundle. It verifies the bundle's checksums, feature schema, feature count, thresholds and a probe score, so request handlers never load models. A bundle that is missing or invalid means rule-only decisions (`MODEL_LOAD_FAILED`), unless MODEL_REQUIRED=true, in which case startup fails.

Until the Phase 3 Redis worker exists, historical features come from PostgreSQL. Inside the request's database transaction, the API records `statement_timestamp()` as feature_as_of. It then reads the same merchant's and account's transactions with occurred_at in `[floor(t) − 30 days, floor(t))`, using the `transactions_account_history` index. History is therefore every transaction committed before feature_as_of that occurred strictly before the event's second. That is prior information only: later-occurring and same-second transactions are excluded even when they were submitted earlier.

Every feature is computable this way. The current transaction supplies amount_minor and merchant_category, and the history rows supply counts, sums, gaps and category counts. Nothing is padded or imputed. A history larger than MODEL_HISTORY_MAX_ROWS, a malformed stored row, an unsupported currency, a merchant category absent from training (its indicator had no training rows), or a feature snapshot behind the event is recorded as a fallback instead of being scored.

### Event-time history versus commit-visible history

The feature contract defines **event-time history**: every transaction of the same merchant and account whose occurred_at is in an earlier second within the last 30 days. Offline training computes exactly that, because it sees the complete dataset.

At request time the API can only use **commit-visible history**: rows that match the event-time condition and were committed before the history statement began (after feature_as_of). The two are equal only if every earlier-occurring transaction had already been decided and committed when scoring began. They differ when:

- **Concurrent requests for the same account** overlap. Each request's snapshot excludes the other's uncommitted row, so both are scored without each other. There is no per-account lock, serialization or ordering guarantee, by design (the race fix concerns idempotency only).
- **Late or out-of-order arrival.** A transaction that occurred earlier but is submitted later is absent from the history of anything scored before it arrived. Already-stored decisions are never re-scored.
- **Failed or rolled-back requests** leave no row, so they never become history.

Consequently the API does **not** enforce strict velocity limits. `prior_count_*` and `prior_amount_24h_log` can undercount under concurrency or late arrival, never overcount: rows from other merchants, later events and same-second events are excluded. Velocity-based statements must be phrased as "based on transactions committed before scoring". Sequential in-order replay (scripts/replay_dataset.py) is the condition under which commit-visible equals event-time history; the parity checks were run under that condition. The per-request history query cost was measured only at concurrency 1 (docs/MODEL_REPORT.md).

The Phase 3 Redis source keeps the same contract and reports its applied watermark as feature_as_of (see Asynchronous processing).

## Asynchronous processing (Phase 3, implemented)

All of this runs under the Compose profile `streaming`. The API does not depend on it: with the default `FEATURE_SOURCE=postgres`, decisions are identical whether or not Kafka, Redis and the workers are running.

### Outbox publisher (`streaming/publisher.py`)

- Takes batches of unpublished outbox rows (schema versions 1 and 2) with `FOR UPDATE SKIP LOCKED`, so concurrent publishers take disjoint batches.
- Produces with an idempotent producer (`acks=all`).
- Marks rows published, with `published_at = clock_timestamp()` and the Kafka partition and offset, only after each delivery report confirms success. The commit then releases the row locks.
- The message key is `[merchant_id, account_id]`, so one account's events go to one partition in **produce order**. That is neither event-time order nor, across concurrent publishers, commit order.
- **Delivery is at least once.** A publisher that dies after Kafka acknowledged but before its mark commits leaves the rows unpublished; they are published again, and Kafka then holds duplicates. Failed deliveries stay unpublished and are retried with backoff (`publish_attempts` and `last_publish_error` record them).

### Review-case consumer (`streaming/cases.py`)

- In one PostgreSQL transaction, it claims `(consumer, event_id)` in `consumer_processed_events`; a conflict means a duplicate and nothing else happens.
- In the same transaction, it loads the stored transaction and requires the same merchant, account and decision as the event; otherwise the event is dead-lettered. For review or block, it then inserts the case from the **stored** decision.
- The Kafka offset is committed only after that transaction commits.
- `UNIQUE (merchant_id, transaction_id)` and a composite foreign key to `transactions (merchant_id, id)` make duplicate cases and cross-tenant cases impossible at the database level.
- Cases keep three concepts separate: `decision` (engine output, copied), `simulated_action` (`none` or `simulated_block`; there are no real payment actions) and `analyst_disposition` (NULL until Phase 5). Reason codes, rule version and digest, and `model_assessment` are retained.
- `python -m streaming.cases --reconcile` creates any missing cases directly from PostgreSQL, for example after Kafka data loss. It is idempotent.

### Redis feature worker (`streaming/features.py`, `app/feature_store.py`)

- Redis stores each account's **raw prior events** (`{prefix}:{merchant|account}:events/values/meta`), not counters. Features are computed with the same `compute_features` used for PostgreSQL history. That shares the definitions: whole seconds, `[t − w, t)` windows, same-second exclusion and 30-day history.
- Applying an event is one Lua script: deduplicate by `transaction_id`, insert, update counters, and trim retention.
- **Late events:** an event older than the account's newest event is applied (`late_applied`) if it is within `30 days + FEATURE_LATE_MARGIN_SECONDS` (default 7 days) of that newest event. Older events are dropped (`late_dropped`). A request whose 30-day window starts before the trim point is `OUTSIDE_FEATURE_RETENTION`, never zero activity. Late events never change already-stored decisions.
- **Applied watermark:** the topic uses broker `LogAppendTime`.
  - After applying a message, `W[p]` is set to its append time.
  - When a partition is fully consumed, `W[p]` is set to the time observed just before the high watermark was fetched.
  - The caught-up check runs on idle polls and at least once per second under traffic. Without that, idle partitions stopped reporting under load (found in the live replay, fixed and covered by a regression test).
  - Since Phase 7 the high watermarks come from one batched ListOffsets request on a separate admin connection, not from per-partition consumer lookups, which queue behind the consumer's fetch long-polls and starved consumption after a Kafka outage. A failed lookup skips the tick (the watermark stays, so requests can only fall back) and replaces the admin client, whose metadata may be stale.
- **Consumer liveness (Phase 7, `streaming/consumer.py`).** Offsets are committed asynchronously after each message (handlers deduplicate redeliveries). The consumer group's state is read from librdkafka statistics; a consumer whose coordinator stays lost longer than `CONSUMER_COORDINATOR_TIMEOUT_SECONDS` raises, and the service's restart loop recreates it.
- **Rebuild:** if the `initialized` marker is missing (first start, or Redis restarted without persistence), the worker reloads every committed transaction from PostgreSQL through the same idempotent script, then writes the marker. This assumes Redis loses data **all at once**: deleting some keys by hand while the marker survives would not be detected (run `python -m streaming.features --rebuild` after any manual change).
- Redis runs with `noeviction`, so a full Redis rejects writes instead of silently dropping history.
- The worker also records, in `feature_comparisons`, the difference between Redis-computed features and the PostgreSQL features the decision used: at consume time (before applying) and from the API's request-time shadow result.

### Feature source switch and freshness

`FEATURE_SOURCE=postgres` (default) or `redis`; `FEATURE_SHADOW_SOURCE=` (default) or `redis`. Shadow results are stored in the event (`shadow_features`) and never affect the decision. Shadow failures are caught inside a savepoint. With Redis as the source, scoring falls back to the rule-only decision (`stale_features`) when:

| Condition | fallback_reason |
|---|---|
| Redis unreachable or timed out | `FEATURE_STORE_UNAVAILABLE` |
| No initialized marker (data lost, rebuild pending) | `FEATURE_STORE_NOT_INITIALIZED` |
| Some partition has no watermark | `FEATURE_WATERMARK_MISSING` |
| Event more than MODEL_FEATURE_MAX_LAG_SECONDS after min(W) | `FEATURE_SNAPSHOT_BEHIND_EVENT` |
| The account has a committed transaction in the window whose event is unpublished or was published at or after min(W) − grace (checked in PostgreSQL) | `FEATURE_PIPELINE_BEHIND` |

Retention, history-limit and malformed-row problems give `invalid_features` (`OUTSIDE_FEATURE_RETENTION`, `HISTORY_LIMIT_EXCEEDED`, `HISTORY_ROW_INVALID`). When none applies, Redis history contains every committed earlier-occurring event of the account, the same commit-visible set the PostgreSQL source reads. The rule relies on one clock for PostgreSQL, the Kafka broker and the worker (true in one Docker VM); the grace (default 1 s) absorbs small skew.

**Measured status:** the Redis source is implemented and tested but not enabled. In a back-to-back replay, commit → features applied was p50 0.38 s and p95 2.1 s, so most requests for recently active accounts fell back with `FEATURE_PIPELINE_BEHIND`. PostgreSQL stays the serving source (docs/STATUS.md).

### Investigation worker (Phase 4)

`investigation/worker.py` claims leased jobs and runs one LangGraph ReAct agent (`investigation/agent.py`): model → read-only tools → model, until a validated `submit_findings` or a budget or retry limit. State is checkpointed in PostgreSQL after every node (thread ID = job ID), so a restarted worker resumes. Live calls reserve an upper-bound token budget atomically before each request (`investigation/budget.py`). Tools (`investigation/tools.py`) take merchant and case from the job, never from the model, and run in READ ONLY transactions. Retrieval (`investigation/rag.py`) runs pgvector cosine search over versioned synthetic playbooks. The configured `feature-hash-v1` vectors are hashed word and word-pair counts, so retrieval today is lexical matching expressed as vectors, not semantic embedding search, and there is no hybrid search. OpenAI embeddings are configurable but have not been run. Investigations only read stored data and write job, provider-call, checkpoint and audit rows: they cannot change decisions or cases, and scoring does not depend on them. Details are in docs/AGENT_DESIGN.md and docs/API.md.

## Analyst experience (Phase 5, implemented)

`dashboard/` is a React 19 + TypeScript single-page app built with Vite. It talks only to the FastAPI endpoints in docs/API.md. In development, Vite serves it on 127.0.0.1:5173 and proxies `/api` to the API (`RISKLENS_API_URL`, default `http://127.0.0.1:8000`), so the browser never needs CORS and no backend address or credential is compiled into the bundle.

- **Authentication (Phase 7).** Analysts sign in individually through OpenID Connect (`app/oidc.py`): authorization code flow with PKCE, the API as confidential client, ID tokens validated with joserfc against the provider's JWKS (issuer, audience, expiry, nonce, signature, verified email). The API then keeps a server-side session (`app/auth.py`, migration 011): only the token's SHA-256 is stored; the browser holds an HttpOnly, SameSite=Lax cookie and a CSRF token for unsafe requests; idle and absolute expiry; sign-out revokes. Locally, Dex plays the identity provider. The dashboard learns who is signed in from `GET /v1/whoami` and keeps nothing in browser storage.
- **Authorization.** Every request resolves to a principal: a merchant API key (service: ingestion and automation; it can no longer change cases) or an analyst with a role per merchant (`viewer` reads; `analyst` also starts jobs and changes cases). Endpoints declare a permission (`transactions:submit`, `transactions:read`, `data:read`, `jobs:start`, `cases:dispose`), and membership is checked on every request, so a revoked membership takes effect at once. The dashboard hides actions the role cannot perform; the API enforces them. Audit records name the individual analyst; records written before Phase 7 keep their merchant-key attribution.
- **Merchant isolation** is enforced by the API on every query (merchant from the key or the analyst's membership); the dashboard holds no tenant logic of its own.
- **Views:** overview counts, recent transactions, case queue (filters, sort and page in the URL), case detail (decision-time evidence vs history retrieved now, model assessment, investigation, case questions, disposition, audit history) and API liveness/readiness.
- **Investigations and questions** are started through the existing idempotent endpoints and followed by bounded polling (exponential backoff, overall timeout, abort on unmount). Fake-provider output is labelled as not a model investigation.
- **Dispositions** (`app/cases.py`) lock the case row, check `expected_version`, apply the transition table, and write the case update, an audit record and a `case.disposition_changed` outbox event in one transaction. The publisher sends feedback events to their own Kafka topic, `risklens.case-feedback`; the transaction-decision consumers never see them. Decision-path reads of the outbox filter on `event_type = 'transaction.decided'`.
- **Worker/API version compatibility.** The API records the versions a job is requested for (`requested_versions`, migration 007). Workers claim only jobs requested for their own agent, prompt and tool-schema versions; anything else is left queued, not attempted, and logged. Since Phase 7 question jobs created before versions were recorded are never claimed automatically, the refusing worker records the waiting reason on the job (shown in the dashboard and audited once), and operators cancel jobs that should not run with `python -m investigation.admin`. Compose builds one image per service, so rebuilding the API does not update the worker; this check turns a stale worker into a visible waiting job instead of silently running old code (as happened once during the Phase 5 walkthrough).
- **Evidence snapshots.** When a job finishes, the worker stores the evidence items its tools returned (`investigation_jobs.evidence_snapshot`), so a citation shows what the run saw, not a later re-query.

## Live-call accounting and observability (Phase 6)

- **Ledger database.** Paid-call accounting (`investigation/budget.py`, `migrations_ledger/`) lives in `risklens_ledger`, separate from the job database that test fixtures clean up. Reservations and charges are per call (`ledger_calls`); spending recorded before the ledger existed is one explicit `historical_carryover` adjustment. Triggers stop live-ledger rows from being deleted, truncated or decreased. Live workers fail closed without a reachable ledger. The job database keeps a per-call copy of reserved and charged tokens for monitoring only.
- **Metrics.** `observability/metrics.py` gives every process (API, investigation worker, publisher, consumers) a Prometheus listener when `METRICS_PORT` is set. Per-process counters and histograms cover HTTP requests by route template, decisions and model fallbacks, publication results, consumer messages and lag, job runs and durations, queue wait, refused (version-mismatched) jobs, provider calls and tokens. The API also reads scrape-time gauges from the job database: outbox backlog and age, jobs by state and provider class, oldest queued job, version mismatches, per-call token records, estimated live cost. Labels are bounded enumerations; no IDs, keys or prompt text. Prometheus and Grafana are an optional Compose profile.
- **Tracing** (optional, `observability/tracing.py`, `RISKLENS_TRACING=otlp|console`): spans for the API request, job creation, worker execution, tool calls, retrieval, provider calls and validation. The W3C `traceparent` of the creating span is stored with the job (`investigation_jobs.trace_context`, migration 009), so the worker's execution span continues the API request's trace across the asynchronous boundary. Attributes pass an allow-list (IDs, codes, counts); prompts, responses, questions, retrieval queries, evidence values and credentials are never recorded, and exceptions are not attached (failed spans carry a reason code). FastAPI 0.165 adds its own HTTP spans; every span passes a sanitizing processor before export that keeps only allow-listed attributes, so concrete URL paths (with case and job UUIDs), queries, client addresses and span events are dropped and route templates remain. Jaeger is an optional service in the monitoring profile.
- **Baseline strategy.** `investigation_strategy=baseline` builds a different LangGraph from the same nodes: a gather step runs a fixed tool plan, then the model may only submit; validation is shared. Baseline jobs carry the baseline's agent and prompt versions, so the Phase 5 compatibility check keeps ReAct and baseline workers from running each other's jobs. It is an evaluation strategy, not an API option.
- **Evaluation.** `evaluation/` holds a held-out synthetic set and a runner that drives the real API, worker, tools, retrieval and validation against the test database, separating workflow, retrieval and answer checks (docs/EVALUATION.md).

## Consistency choices

Feature timestamps, the feature source, versions and fallback reasons are stored with each model decision. Stale or missing features fall back to the rule-only decision. The current transaction and same-second transactions are excluded from history in training and in both serving sources.

There is **no per-account serialization**. Concurrent same-account requests do not see each other; late-arriving events are not seen by decisions made before they arrived; Kafka partitioning by account orders produce operations, not event time. Velocity features can therefore undercount, never overcount, and RiskLens makes no strict velocity-enforcement claim. `test_concurrent_same_account_transactions` documents this behavior.

## Deployment

Build locally in Docker Compose. Deploy a measured subset to AWS later. OpenAI provides LLM inference through a backend API call. Self-hosted GPU inference, Flink, multiple VMs, and multiple agents are later extensions with explicit performance comparisons.

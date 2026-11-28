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

Redis aggregates in Phase 3 must keep the same contract, report their own feature_as_of and freshness, and meet the consistency requirements in docs/phases/03-streaming.md.

## Asynchronous processing

The future outbox publisher reads committed records, publishes `transaction.decided` to Kafka, then marks them published after broker acknowledgement. Delivery is at least once. Consumers must deduplicate by event_id because a crash between publish and acknowledgement persistence can cause redelivery.

A feature worker maintains per-merchant, per-account behavioral aggregates in Redis. A review router creates a case for review/block decisions. The investigation worker uses LangGraph and OpenAI, persists validated evidence-backed summaries, and reports incomplete or failed runs explicitly.

## Analyst experience

React communicates with FastAPI for case lists, evidence, dispositions, and case questions. API requests authorize access by merchant and analyst role. Dispositions write audit records and feedback events in a transaction. Repeated or concurrent updates require version checks.

## Consistency choices

Initial Redis features describe previously processed events and may lag. Store feature timestamps, versions, and freshness with each model decision. Treat stale/missing features through a documented review/fallback policy. Exclude the current transaction from historical aggregates during training and serving. Strengthen same-account ordering and concurrency guarantees before claiming velocity-based prevention.

## Deployment

Build locally in Docker Compose. Deploy a measured subset to AWS later. OpenAI provides LLM inference through a backend API call. Self-hosted GPU inference, Flink, multiple VMs, and multiple agents are later extensions with explicit performance comparisons.

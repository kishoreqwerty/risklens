# Current implementation status

Updated 2026-12-12.

## Current phase

Phases 1–5 are complete and committed; Phase 6 is committed at its checkpoint. **Phase 7 (hardening) is in progress and not committed**: the work below is in the working tree for review. Phase 8 has not started.

**Phase 6 at this checkpoint**
- **Implemented and verified offline** (fake and scripted providers, synthetic data): evaluation framework (held-out set `eval-v1`, workflow/retrieval/answer layers, outcome classes and comparability rules, versioned checks, diagnostics saved before cleanup); fixed evidence-plus-summary baseline and its comparison with ReAct on the same cases; optional tracing with sanitized export; Prometheus monitoring (optional Prometheus/Grafana/Jaeger); live-call accounting protections (separate ledger database, triggers, fail-closed live workers, frozen legacy row, explicit historical carry-over).
- **Live evidence:** one authorized live comparison (2026-12-01): the baseline completed after two repairs; ReAct was stopped by the token budget before its fourth request. **No comparable live pair; no completed live ReAct investigation** (the two Phase 4 live runs also ended incomplete). Ledger: 66,548 charged, 0 reserved, 18,452 of 85,000 remaining.
- **Remaining limitations (as of Phase 6; see Phase 7 for the streaming failures and analyst accounts):** lexical hashed-vector retrieval (held-out recall@3 0.68, weak on paraphrases); in-memory trace storage only; deterministic proxy checks by one author, no LLM judge or independent review; `checks-v2` was revised after seeing the live result (see below); no long load tests.
- **Evaluator history.** `checks-v1` produced every recorded result up to and including the live comparison; those results, the frozen manifest `live_comparison_v1.json` and the run's errata are kept unchanged. `checks-v2` was written **after, and informed by, the live result**, so its re-application to that run is a diagnostic re-reading, not a fresh held-out quality measurement. A fair test of `checks-v2` needs runs and scenarios it was not shaped on.

- **Phase 1–2:** transaction API, persistence, idempotency, synthetic-data models and API scoring. Isolation Forest stays in shadow mode. The API runs rules-only by default.
- **Phase 3:** Kafka publisher, review cases, Redis features. PostgreSQL remains the serving feature source; Redis serving is implemented but disabled.
- **Phase 4:** one LangGraph ReAct agent with four read-only tools, pgvector retrieval over a synthetic playbook corpus, merchant-scoped case and investigation APIs, and an atomic live-call token budget. Verified offline with fake providers. **Two live runs (2026-11-29); neither was marked complete** (run 1: truncated output; run 2: model-reported insufficient evidence). Run 2 verified the money handling and truncation recovery. The revised completion semantics have been tested **offline only**. See Phase 4 results.
- **Phase 5:** React + TypeScript analyst dashboard on the real API; dispositions with a transition table, optimistic concurrency, audit records and feedback events written atomically; evidence snapshots for citations. Phase 5 sign-in was a merchant key held in browser memory; Phase 7 replaced it with individual analyst sign-in and roles.
- **Phase 6 (in progress; one live comparison run 2026-12-01, not comparable):** live-call accounting in a separate, tamper-resistant ledger database; held-out synthetic evaluation set and runner (fake provider: workflow behaviour only); fixed-evidence baseline vs ReAct comparison (machinery verified offline); optional tracing; Prometheus metrics with bounded labels and optional Prometheus/Grafana/Jaeger. No live evaluation has been run. See Phase 6 results.
- Everything runs as a local Docker Compose development system. Nothing is deployed. All data are synthetic, and no result here is a real-world fraud-accuracy or model-quality claim.

## Phase 7 (hardening) — in progress, 2026-12-01

Scope this session, in the order requested: analyst authentication and authorization; the intermittent streaming failures; incompatible and legacy queued jobs; a bounded reliability check; verification and documentation. Scoring configuration (rules-only API, PostgreSQL features), PostgreSQL features and Isolation Forest shadow mode are unchanged. No paid calls, no budget change, no deployment.

### 1. Analyst authentication and authorization

- **Sign-in:** OpenID Connect authorization code flow with PKCE (S256). The API is the confidential client (`app/oidc.py`). ID tokens are validated with joserfc (Authlib 1.9.10's JOSE library) against the provider's JWKS: signature, issuer, audience, expiry, nonce and `email_verified`. The sign-in state is single use, expires after 10 minutes and is bound to the browser by a short-lived cookie (this prevents login CSRF; found during the work and covered by a test). `return_to` must be a relative path.
- **Sessions:** stored in PostgreSQL (migration 011). Only the SHA-256 of the token is kept. The cookie is HttpOnly and SameSite=Lax. Unsafe methods need a CSRF token. Sessions expire after 30 minutes idle or 8 hours in total; sign-out revokes the session. The dashboard keeps nothing in browser storage.
- **Roles and memberships:** each analyst has a per-merchant membership with role `viewer` or `analyst`. Memberships are managed with `python -m app.analysts`, and every change appends a membership event.
- **Permissions:** the permission matrix is enforced on every endpoint (docs/API.md). This covers evidence, questions, investigations and dispositions, and includes the merchant-membership check on every request.
- **Merchant API keys:** they remain for ingestion and automation, but can no longer change cases. The browser sign-in with a key is gone: the dashboard has no key form, and a request carrying both a session and a key is rejected.
- **Attribution:** new audit records name the analyst (dispositions: `actor`, `disposition_by = analyst:<email>`; job requests: `requested_by`). Historical records are untouched: the development database's one earlier disposition still reads `merchant:demo-merchant-a`, and the dashboard labels such records as merchant-key changes with no individual recorded.
- **Local identity provider:** Dex v2.46.1 (Compose profile `auth`). `scripts/setup_auth.py` generates its configuration, the client secret and three analysts. All three files are git-ignored and mode 600, and the passwords are never printed.
- **Tests:**
  - `tests/test_auth.py` (20 tests): sign-in, cookie flags, hash-only storage, invalid tokens (audience, issuer, nonce, expiry, wrong key, unverified email), single-use state, open redirect, login CSRF, not configured, viewer refusals, analyst actions and audit, service key refused for dispositions, CSRF, cross-merchant access, several memberships, session plus key, absolute and idle expiry, logout, immediate effect of a revoked membership.
  - `tests/test_dashboard_api.py`: updated.
  - Dashboard: 9 new tests (roles, attribution, sign-in errors, merchant switch, sign-out with CSRF, waiting reasons).
  - Browser: 5 Playwright journeys through a real per-run Dex sign-in: the full analyst journey; a deep link that survives sign-in; cross-merchant isolation (404, and 403 `NOT_A_MEMBER` for direct calls); a viewer who can read but gets 403 from the API for direct attempts; sign-out after which the old cookie gets 401 `SESSION_EXPIRED`.
  - The local development setup (`dex/config.local.yaml` + `.env.auth`) was also checked with a headless browser: viewer and analyst sign-in, roles, and sign-out.

### 2. Intermittent Redis/Kafka failures: diagnosis

The earlier CI logs (Phases 3–6) contained three distinct causes:

| Observed failure | Cause | Class | Change |
|---|---|---|---|
| 4 setup errors: `ensure_topic` TimeoutError | the broker did not create a topic within 30 s on a heavily loaded host | environment | none (an explicit error is correct) |
| `test_redis_features_match…` KafkaException; `test_redis_loss…` "one more item" | `get_watermark_offsets` timed out in the feature worker's idle tick; the exception escaped the consumer loop and killed the worker (in tests nothing restarts it; in production the process restarts after 5 s) | **product defect** | housekeeping failures skip the tick, leave the watermark unchanged (requests can only fall back), are logged and counted |
| `test_redis_source_fallbacks_are_explicit`: `stale_features` instead of `scored` | the 100 ms request-path Redis budget was exceeded on a loaded host, giving `FEATURE_STORE_UNAVAILABLE` (correct product behaviour) | test assumption | that test now sets an explicit 2 s budget because it tests freshness rules; a new test checks that a Redis that accepts connections but never answers costs under 2 s with a rule-only fallback |

- **Reproduction:** with fault injection (an admin client that times out three times), the new test fails on the committed Phase 6 code with exactly the CI error and a dead worker ("worker alive=False, worker error=KafkaException(_TIMED_OUT …)"). It passes with the fix.
- **Diagnostics in the test helpers:**
  - `consume` now fails with processed/expected counts when its watchdog fires.
  - `advance_watermarks` waits for an explicit condition: every partition reports a watermark later than the last publication plus the product's 1 s grace. It previously stopped after 25 empty polls, whether or not the worker had been assigned partitions.
  - Thread-based tests capture worker exceptions and assert that their threads stopped.
- **A bug introduced and fixed along the way:** my first version of the readiness condition ignored the 1 s grace, and two tests failed. The fix uses the condition the product itself applies, not a longer wait.
- **Another hang found during repeated runs:** a test passed but left a feature-worker thread blocked in a synchronous offset commit. Librdkafka reported the commit request as stuck in its GroupCoordinator out-queue, and the pytest process hung at exit. Consumer threads in tests are now daemon threads and are asserted to stop. The product side is in section 4.
- **Repeated runs of the streaming suite on the isolated CI replica:** 7 runs during the successive fixes, all passed (31–33 tests, 32–47 s each); the last 2 ran the final code. One earlier run passed but exposed the hung commit above. Passing reruns are not proof that every timing issue is gone. The setup timeouts under extreme host load (class 1) can still happen.

### 3. Incompatible and legacy queued jobs

- **Legacy question jobs:** question jobs created before migration 007 carry no versions. Before this change any worker ran them. They are now never claimed automatically (`COMPATIBLE … ELSE FALSE`).
- **Waiting reasons:** a worker that refuses a waiting job records why on the job (migration 012: `waiting_reason` `VERSION_MISMATCH` / `LEGACY_UNVERSIONED`, both version sets, `waiting_since`). It appends one `<kind>.waiting` audit record per reason and worker version, even across worker restarts. The API and dashboard show the reason, and claiming the job clears it.
- **No retries:** status, attempts and history are not changed, so there is no retry loop.
- **Operator recovery:** `python -m investigation.admin waiting|cancel` (docs/OPERATIONS.md). Cancel sets `failed` / `OPERATOR_CANCELLED` and records the operator and note in the result and an audit record. Jobs held by a live worker cannot be cancelled. Rows are kept.
- **Tests:** waiting reason and a single audit record across two stale processes; a legacy question that is never run; listing and cancelling it; a double cancel; a live lease that blocks cancel; plus dashboard rendering tests. The development database has no unfinished jobs (`investigation.admin waiting` returns `[]`).

### 4. Bounded reliability check

`scripts/reliability_check.sh` with `scripts/reliability_load.py` (docs/OPERATIONS.md). It runs a disposable stack with per-run containers, network and memory limits, synthetic traffic and a fake investigation worker. A resource guard runs before every phase. Nothing of the development stack or other projects is used.

**Environment:**
- Apple M5 Pro, Docker Desktop VM with 15 CPUs and 7.7 GiB.
- Other projects were running: their containers used 67–70 % of Docker's memory, and the host 1-minute load was 4–9 during the runs.
- One uvicorn worker. The API opens one PostgreSQL connection per request (no pool).
- Rules-only scoring with PostgreSQL features (the development configuration).
- Load: 8 client threads with a **rate cap of 80 requests/s** and 10 % duplicate retries; 30 s per phase.
- **Throughput equals the configured cap, so it is not a capacity measurement. Nothing here is a production-scale claim.**

**What the first runs found (all real product problems, each reproduced on the isolated stack):**
1. **Feature worker crawling after a Kafka pause.** After Kafka was paused for 10 s, the feature worker's consumption fell to about one message per 4 s and never caught up. A py-spy dump showed it almost always inside `get_watermark_offsets(cached=False)`. Those per-partition lookups, six per tick and every second under traffic, queue behind the consumer's fetch long-polls. Running the same worker with a 30 s tick caught up in about 20 s, which confirmed the cause.
   - Fix: one batched ListOffsets request on a separate admin connection. The lag metric now uses the cached high watermark, with no request.
2. **Consumers silently dropping out of their group.** Both consumers then sometimes left their group for good ("session timed out … group coordinator (broker -1)", with coordinator requests queued indefinitely) and stopped consuming without an error. Restarting the process fixed it.
   - Fix: commits are asynchronous, because the synchronous commit is what hung. The consumer-group state is read from librdkafka statistics, and a consumer whose coordinator stays lost for longer than `CONSUMER_COORDINATOR_TIMEOUT_SECONDS` (90) raises, so the existing restart loop recreates it. Unit-tested with a fake consumer. **It did not trigger in the final runs, so it has not been exercised against a real lost coordinator.**
3. **Feature watermarks stuck after a pause.** The admin client then failed every tick with `FENCED_LEADER_EPOCH` (stale metadata after the pause).
   - Fix: the admin client is discarded after a failure. In the final runs this happened once per Kafka pause and recovered on the next tick.

**Final run (all phases passed; a second full run also passed every phase, but the host went to idle sleep for 301 s during its Redis phase, so its numbers are not used):**

| Phase | Requests | Status | Latency p50 / p95 / p99 / max (ms) | Duplicates replayed | Peak backlog (unpublished / cases behind) | Drain after load |
|---|---|---|---|---|---|---|
| baseline | 2,400 | 2,198×201, 202×200 | 25.4 / 37.1 / 61.7 / 112 | 202 / 202 | 16 / 4 | 0.1 s |
| Kafka paused 10 s | 2,400 | 2,197×201, 203×200 | 25.5 / 41.9 / 79.2 / 115 | 203 / 203 | 750 / 82 | 0.6 s |
| publisher, case consumer, feature worker restarted | 2,400 | 2,197×201, 203×200 | 24.7 / 39.0 / 70.3 / 95 | 203 / 203 | 53 / 10 | 0.6 s |
| PostgreSQL paused 5 s | 2,400 | 2,192×201, 202×200, **6×503** | 21.0 / 37.8 / 51.6 / **5,149** | 202 / 202 | 18 / 4 | 0.6 s |
| Redis paused 10 s | 2,400 | 2,197×201, 203×200 | 23.3 / 45.5 / 72.3 / 122 | 203 / 203 | 16 / 6 | 0.1 s |

How to read the table:
- Latency is client-measured for accepted requests (201/200).
- "Drain" is the time from the end of load until the outbox was empty, every review/block decision had its case, and every feature partition reported a fresh watermark.
- During the PostgreSQL pause, requests waited up to the 5 s connect timeout and then got 503. Those 6 keys were not stored; a client retry with the same key would succeed.
- The Redis pause did not affect requests, because the API serves features from PostgreSQL.
- Client dispatch lateness was not measured; the load uses closed-loop pacing.

**Invariants over the whole run (verify):**
- 10,981 accepted keys → 10,981 transactions, at most one row per idempotency key, 0 accepted-but-missing.
- 10,981 decision outbox events, all published, and 10,981 distinct events on the decision topic (no redeliveries in this run).
- 1,461 cases for 1,461 review/block decisions, no duplicates.
- 10,981 events processed by the case consumer, 0 dead letters.

**Feedback:** 20 open cases, each with three concurrent requests (two identical and one conflicting).
- Exactly one change was applied per case (20 × 200, 40 × 409), and every case ended at version 2.
- 20 distinct feedback events reached `risklens.case-feedback`, with 0 on the decision topic.
- 20 audit records, all naming the individual analyst.

**Jobs:** 10 cases, each requested twice concurrently while the fake worker restarted. Each pair returned the same job; there was one job per case, all 10 completed after 1 attempt, and the slowest finished in 1.1 s.

### 5. API connection pooling (2026-12-12, in the working tree, not committed)

- **What changed:** the API borrows PostgreSQL connections from one `psycopg_pool.ConnectionPool` per process instead of opening a connection per request (`app/main.py`; `psycopg-pool==3.3.3` is now a direct dependency). The pool has a minimum of 1 and a maximum of 5 connections and waits at most 2 s for a free one. Pooled connections use the same connect timeout, `statement_timeout` and `dict_row` settings as `app.database.connect` (checked: `SHOW statement_timeout` on a pooled connection reads `5s` for the configured 5,000 ms). Every request handler and the auth dependency borrow through one `database()` helper. A request never holds two connections at once: the auth dependency returns its connection before the handler borrows. The metrics collector and command-line tools (`app.database.migrate`, `app.analysts`) still open their own connections.
- **Lifecycle (verified):**
  - **Startup:** the schema check runs on a pooled connection. Against a database without the schema, startup fails with `UndefinedTable` and leaves 0 connections behind (probe against the `postgres` maintenance database, read-only).
  - **Shutdown:** the pool closes, and backends on `risklens_test` return to the pre-start count (probe: 2 pooled connections while running, 0 extra after shutdown). The pool can grow to 2 at startup because the schema check waits for the first connection.
  - **Failed transactions:** leaving a request's connection block with an exception rolls the transaction back before the connection goes back to the pool. The pool's own fallback rollback is not needed (new test, below).
  - **No session state:** the app sets no session-level state (`SET`, session advisory locks, `LISTEN`, autocommit changes), so a rollback fully cleans a connection for the next borrower.
- **Pool exhausted:** when all 5 connections are held, a request waits 2 s and returns 503 (`PoolTimeout` is an `OperationalError`, which the existing 503 handler covers). Requests succeed again once connections are released (`test_case_queue_returns_503_when_pool_is_full_and_recovers`).
- **Why 5 tests failed after the switch:** each simulated a database failure by replacing `app.main.connect`, which the handlers no longer call. The fault was therefore never injected:
  - the race-recovery test recorded no steps (`[] == ['rolled_back', 'reread']`), in 3 parameter cases;
  - the two rollback tests reported `DID NOT RAISE RuntimeError`.

  The application was not at fault. A new fixture, `pooled_connections` (`tests/conftest.py`), routes one app's pool borrows through a wrapper around the real pooled borrow, so commit, rollback and the return to the pool are the pool's own. The tests keep their simulated faults and assertions unchanged:
  - `test_unique_violation_recovers_only_after_rollback` (3 cases);
  - `test_later_write_failure_rolls_back`;
  - `test_model_writes_roll_back_together`.
- **New regression test:** `test_failed_request_is_rolled_back_before_its_pooled_connection_is_reused`.
  - **Setup:** a server-side error (`SELECT 1/0`) is injected after the transaction and audit inserts, which leaves the connection in a failed transaction holding uncommitted rows.
  - **Checks:** the test borrows every pooled connection and finds the same backend back in the pool, idle and without those rows. It also checks that the pool logged no "rolling back returned connection" warning, and that a retry with the same key returns 201, not a replay, with exactly 1 row in each table.
  - **Mutation check:** with psycopg's rollback-on-error disabled, the test fails on the warning assertion.
- **Test race found and fixed:** `test_concurrent_edits_cannot_silently_overwrite` failed intermittently (about half of repeated runs) with psycopg `OutOfOrderTransactionNesting`. The cause was in the test fixture, not the application or the pool: both threads lazily created the same signed-in analyst on the fixture's single shared connection, so their `connection.transaction()` blocks interleaved. The fixture already had this race before pooling. A lock around the one-time sign-in fixed it; the two disposition requests still run concurrently through the API. 8 of 8 repeated runs then passed.
- **Verification (development Compose stack, `risklens_test`, `INVESTIGATION_PROVIDER=fake`, Kafka and Redis database 15 for the streaming tests, paid test disabled):**
  - `ruff check .`: clean.
  - Affected tests: 7 passed.
  - `test_api.py`, `test_api_models.py` and `test_dashboard_api.py` together: 35 passed in each of 5 repeated runs after the fix.
  - Full backend suite after the fix: **272 passed, 1 skipped** (the paid live test) in each of 2 completed runs (75.4 s and 71.1 s).
  - A third full run did not finish. After 54 minutes, pytest was blocked on a lock wait while holding Kafka and Redis connections and 4 client-side PostgreSQL sockets that the server no longer listed. It was stopped and its container removed. The test that hung was not identified. During that run another project's container on the same Docker host used about 6 CPUs and 4 GiB, and the host load average reached 35.
  - Earlier, the first full run, before the fixture race was found, also gave 272 passed, 1 skipped. One full run before the fix gave 1 failed, 271 passed, 1 skipped. Its failing test was not captured; the only failure reproduced in repeated targeted runs was the fixture race above.
  - Host load was high (1-minute load average about 20), so run times varied from 71 s to 304 s. An export of `HEAD` without pooling and the pooled tree took 58.3 s and 24.8 s, run one after the other, for `test_investigation.py` plus `test_api.py`. No speed difference is attributed to pooling.
  - The development database and the live ledger were not touched. No paid calls.
- **Configurable since then:** `DB_POOL_MAX_SIZE` (default 5, 1–100) and `DB_POOL_TIMEOUT_SECONDS` (default 2.0, more than 0 and up to 60). Both apply per API process, and invalid values stop startup; see docs/OPERATIONS.md.
- **PostgreSQL restart measurement (one run, 2026-12-13 00:43 UTC):**
  - **Setup:**
    - A disposable stack built the way `scripts/reliability_check.sh` builds one: per-run container names and network, memory limits, readiness loops, and its resource guard (load 11.97 against a limit of 15; Docker memory 82% against 85%).
    - Only PostgreSQL and the API ran. The API ran the working tree, mounted read-only, with the default pool (5 connections, 2.0 s) and no restart policy.
    - A probe container on the same network sent authenticated `GET /v1/cases?limit=1` at a fixed 5 requests/s with a 5 s client timeout. In parallel it opened a fresh connection and ran `SELECT 1` every 0.2 s.
    - After a warm-up of 10 consecutive 200s and 5 s of baseline, only PostgreSQL was restarted (`docker restart -t 10`; PostgreSQL logged a fast shutdown). Probing stopped after 5 consecutive 200s once the database was ready, with a 60 s limit that was not reached.
  - **Timeline:** time 0 is when the host started the restart. A fresh `SELECT 1` first failed at 0.31 s and succeeded again at **0.78 s**, which marks the database as ready. PostgreSQL's own log shows the fast shutdown at 41.929 and "ready to accept connections" at 42.547 (UTC seconds).
  - **Results by phase:**

    | Phase | Requests | 200 | 503 | Other HTTP errors | Client timeouts |
    | --- | --- | --- | --- | --- | --- |
    | Before the restart | 27 | 27 | 0 | 0 | 0 |
    | Restart until the database was ready | 4 | 2 | 2 | 0 | 0 |
    | After the database was ready | 5 | 5 | 0 | 0 | 0 |

    The two 503s came back in 8–9 ms. Each corresponds to one "discarding closed connection" warning from the pool for the two connections it held (it had grown to 2 at startup), so they were not checkout timeouts. One request sent at 0.67 s waited 585 ms inside the API and then returned 200 once the pool reconnected.
  - **Recovery:**
    - The first request sent after the database was ready returned 200, 0.09 s after readiness. That request began the 5 consecutive 200s.
    - The fifth of those finished 0.90 s after readiness, which is set by the 5 requests/s probe rate.
    - **The API recovered without a restart:** restart count 0, the same start time before and after, and still running.
  - **Limits of this measurement:** one run, low rate, two pooled connections, timing resolution of 0.2 s.
    - The restart-begin time comes from the host clock; all other times come from the probe container's clock.
    - A first attempt was invalid: the probe read the restart marker while the host was still writing it, and crashed. The marker is now written atomically.
    - A second attempt was stopped by the resource guard before probing (load 16.0 against 15).
    - The scripts are in the session scratchpad, not the repository.
    - No application code was changed for this measurement.
- **Not done:**
  - There is no connection check on borrow. As measured above, a restart costs about one fast 503 per pooled connection, only until the database is ready again. A larger or busier pool would lose more requests this way; that was not measured.
  - The metrics collector does not use the pool.
  - Pool behaviour under load was observed only indirectly: the 30-minute sustained run at 48 requests/s with pool 5 had no timeouts or errors (section 12). Pool occupancy was not sampled.
  - The running development API container still runs the previous image until it is rebuilt.

### 6. HTTP request limits (2026-12-13, in the working tree, not committed)

The spec asks for "API rate limiting, request size limits" without details. Choices made are marked "Chosen".

**Body size** (`app/limits.py`, `BodySizeLimit`, a pure ASGI middleware):
- **Coverage:** every route.
- **Limit:** `MAX_REQUEST_BODY_BYTES` (default 65,536; chosen: the largest legitimate body is a transaction or a disposition note of at most 500 characters).
- **Response:** 413 `REQUEST_TOO_LARGE`, before routing, authentication, the rate limiter or any database access; the connection is closed.
- **Reading:**
  - A declared `Content-Length` over the limit is refused without reading the body.
  - A chunked or streamed body is read only until it passes the limit (at most the limit plus the read that crossed it).
  - Accepted bodies, at most the limit, are replayed to the application, so memory per request is bounded.

**Rate** (`RateLimiter`):
- **Keying:** per authenticated merchant.
- **Window:** fixed windows of `RATE_LIMIT_WINDOW_SECONDS`, at most `RATE_LIMIT_REQUESTS` per window (defaults 60 s and 1,200, which is 20 requests/s on average; chosen); `0` turns it off.
- **Response:** 429 `RATE_LIMITED` with `Retry-After`, the seconds until the window ends.
- **Coverage:** every route that authenticates through `principal_for` / `merchant_for`, which is every `/v1` route except `/v1/whoami` (21 routes). Not limited: `/health/*`, `/auth/*` and `/v1/whoami`.
- **Counting** (chosen: PostgreSQL, so the default Compose stack stays `db` + `api` and every process shares one count):
  - The `api_rate_limits` table (migration 013) gets one atomic `INSERT … ON CONFLICT DO UPDATE … RETURNING` per limited request.
  - Finished windows are deleted when a merchant's next window starts.
  - A request counts after authentication and before payload validation, so malformed and replayed requests count. Rejected requests count until the window ends.
- **Counter unavailable:** 503, the same as any database failure on those routes. If the table is missing while the limit is on, the API refuses to start.
- **Metric:** `risklens_http_limited_total{reason}`.
- **Unchanged:** authentication, merchant isolation, idempotency (a 429'd submission retried after the window is processed once, then replays) and connection pooling.

**Related changes:**
- **`scripts/reliability_check.sh`** now sets `RATE_LIMIT_REQUESTS=0` for its isolated API, because it drives up to 80 requests/s through two merchants on purpose.
- **`tests/test_validation.py`** has no database, so it runs with the rate limit off.
- **Two fault-injection tests in `tests/test_api.py`** target the transaction's connection by borrow order, so they also run with the rate limit off.
- **`.env.example`** lists the three settings.

**Tests: `tests/test_limits.py`, 13 tests** (1,024-byte limit, 5 requests per 10 s, fixed clock):
- **Body size:**
  - a body of exactly 1,024 bytes gets 201; 1,025 bytes gets 413 with no transaction, audit or outbox row and no rate-limit count;
  - a streamed oversized body (no `Content-Length`) gets 413 with no writes, and a streamed body within the limit gets 201;
  - the middleware alone stops at 1,280 bytes of an endless stream, and a declared `Content-Length` over the limit gets 413 without the body being read;
  - real uvicorn on a socket answers an unfinished chunked body (1,280 bytes, no final chunk) with 413 without waiting for the rest.
- **Rate:**
  - 12 concurrent requests from one merchant: exactly 5 × 200 and 7 × 429, all with `Retry-After: 10`, and a count of 12;
  - `Retry-After: 7` at 3.4 s into a window;
  - merchant B gets 200 while A is limited;
  - A recovers in the next window, and the old window is deleted;
  - a 429'd transaction writes nothing, then after the window gives 201 followed by a 200 replay;
  - two app instances share one count;
  - 401s are not counted;
  - `0` disables the limit and writes no counter;
  - counter unavailable gives 503 with no writes.
- **Stability:** 5 consecutive runs, all 13 passed. An earlier version of the real-server test hit a broken pipe in its own client (it kept sending after the 413); the client now sends the whole partial body in one write.

**Verification** (`risklens_test`, fake provider; the full suite also used Kafka and Redis database 15):
- `ruff check .`: clean.
- The affected API, model, dashboard, auth, validation and metrics tests plus `test_limits.py`: 94 passed.
- **Full backend suite: 301 passed, 1 skipped** (the disabled paid live test) in 57.7 s.
- Example responses with the default limits: 1,200 requests got 200 and the next got 429 with `Retry-After: 30`; a 65,537-byte body got 413 (docs/API.md).
- The development database and the live ledger were not touched.

**Not done:**
- Migration 013 is not applied to the development database, and the running development API still runs the previous image. Apply 013 (`python -m app.database`) before starting the new image.
- No per-IP or unauthenticated-request limiting: `/auth/*` and 401 floods need a reverse proxy.
- Fixed windows allow short bursts of up to 2 × the limit at a window boundary.
- Each limited request adds one database write.
- No load test of the limiter.
- Queue backpressure and bounded worker concurrency are next.

### 7. Investigation job backpressure (2026-12-13, in the working tree, not committed)

The spec asks for "backpressure" without limits. Choices made are marked "Chosen".

**Paths traced:** both submission paths go from the API (`POST /v1/cases/{id}/investigations` and `/questions`) to `investigation/jobs.create_job`. It inserts with `ON CONFLICT (merchant_id, dedup_key) DO NOTHING` plus a `<kind>.requested` audit record in one transaction; otherwise it returns the existing job, or 409 if the request differs. Workers claim compatible jobs with `FOR UPDATE SKIP LOCKED`. Jobs requested for other versions stay `queued` with a `waiting_reason` until an operator cancels them (failed / `OPERATOR_CANCELLED`).

**Limits** (API settings; all chosen):
- `INVESTIGATION_QUEUE_MAX_PER_MERCHANT` = 20 and `INVESTIGATION_QUEUE_MAX_TOTAL` = 100 unfinished jobs, with `INVESTIGATION_QUEUE_RETRY_AFTER_SECONDS` = 30.
- Rationale: one worker runs 2 jobs at a time, and live jobs took 11–19 s, so 100 jobs is about 10–15 minutes of work.

**Counted states:** `queued` and `running`, including running jobs with an expired lease and queued jobs waiting for a compatible worker. A slot frees when the job reaches `completed`, `incomplete` or `failed`, through the worker or an operator cancel.

**Admission** (`create_job(..., limits=...)`):
- A transaction-scoped advisory lock serializes admissions across all API processes.
- Inside it, the existing job for the key is returned first, so idempotency holds when full and a changed question under a used key is still 409. Then the merchant and total counts are checked, and only then are the job and audit record inserted.
- Workers, reads and ingestion never take the lock.
- Migration 014 adds a partial index on unfinished jobs.

**Refusal:**
- 503 `{"code": "QUEUE_FULL", "scope": "merchant"|"total", "message", "limit", "unfinished", "retry_after_seconds"}` with `Retry-After`. The code tells it apart from the 503 for an unavailable database.
- Nothing is written: no job and no audit record.
- Metric: `risklens_investigation_jobs_queue_full_total{kind, scope}`.

**Tests: `tests/test_job_queue.py`, 6 tests** (limits 2 per merchant / 3 in total; fake provider; competing submissions released together by a `threading.Barrier`):
- **Both paths at the merchant limit:** each gets 503 `QUEUE_FULL` with `Retry-After: 30`, and the job and `*.requested` audit counts stay at 2.
- **Repeats while full:** the investigation and question repeats return the same job (200), and a changed question under a used key is still 409.
- **Merchant B while A is full:** B gets 202 while A is at its limit; then the shared queue (3 of 3) refuses both merchants with scope `total`.
- **Last slot:** 8 concurrent new jobs (1 investigation and 7 questions) competing for one slot through two app instances: exactly **1 × 202 and 7 × 503**, 2 jobs and 2 audit records. With the advisory lock removed, the same test failed 4 times out of 5 (more than one admitted); with it, 5 runs out of 5 passed.
- **Full queue does not block other work:** case and job reads (200) and transaction ingestion (201) work while full; a running (claimed) job still counts; the fake worker drains the queue, and new jobs are then admitted.
- **Operator cancel:** a stale worker leaves 2 jobs queued with `VERSION_MISMATCH`, and they block a new one. `python -m investigation.admin cancel` turns one into failed / `OPERATOR_CANCELLED`, and the next submission is admitted.

**Example with the defaults:** 20 question submissions got 202 and the 21st got 503 `QUEUE_FULL` (`scope` `merchant`, `limit` 20, `Retry-After: 30`; docs/API.md).

**Other change:** `tests/test_evaluation.py::test_live_runner_loads_the_newest_manifest_and_enforces_it` assumed the v2 manifest still matches the code, but v2 pins `investigation/jobs.py` and was run once on 2026-12-13.
- The test now asserts the runner refuses v2, naming the changed file.
- It checks acceptance against a manifest re-frozen from the current code.
- **Any future live run needs a new freeze.**

**Verification** (`risklens_test`, fake provider; the full suite also used Kafka and Redis database 15):
- `ruff check .`: clean.
- `test_job_queue.py`: 6 passed, 5 runs in a row.
- `test_investigation.py`, `test_dashboard_api.py`, `test_evaluation.py`, `test_metrics.py`, `test_tracing.py`: 120 passed, 1 skipped, plus the one evaluation test above, fixed and rerun.
- **Full backend suite: 307 passed, 1 skipped** (the disabled paid live test) in 57.4 s.
- The development database (0 unfinished jobs, read-only check) and the live ledger were not touched. No paid calls.

**Not done:**
- Migrations 013 and 014 are not applied to the development database.
- `Retry-After` is a fixed hint, not a backlog estimate.
- Jobs created directly by the evaluation harness are not limited.
- Every admission takes one global lock, which is fine at investigation rates but not measured under load.
- Bounded worker concurrency was already a setting (`INVESTIGATION_WORKER_CONCURRENCY`, default 2) and is unchanged.

### 8. Backup and restore verification (2026-12-13, in the working tree, not committed)

This is the backup/restore part of spec item 4 ("…backup/restore verification"); item 3 is sustained load.

**What was built:**
- `scripts/recovery_drill.sh` with its driver `scripts/recovery_drill.py`: a repeatable drill on a disposable stack (a source PostgreSQL server, a separate destination server and an API, all per-run containers on a per-run network; resource guard as in the reliability check).
- `docs/OPERATIONS.md`, "Backup and restore": the exact commands for the Compose stack and the ledger reconciliation procedure.
- `*.dump` and `backups/` added to `.gitignore` and `.dockerignore`.

**Drill run, 2026-12-13 02:59 UTC** (PostgreSQL 16.16 with pgvector 0.8.7; fake provider; synthetic data; host load 3.6 of 15, Docker memory 34%). **All checks passed, exit 0**, and a repeat earlier in the session also passed.

- **Seeded and recorded before backup:**
  - transaction `458ec2a9…` (decision `review`, `AMOUNT_REVIEW_THRESHOLD`);
  - case `1b4bb08e…`, after an analyst disposition: `in_review`, version 2, `confirmed_fraud`, `disposition_by` `analyst:drill.analyst@risklens.invalid`, with its `case.disposition_changed` audit record naming the analyst, issuer and role;
  - a completed fake-provider investigation `110a2849…` (`completed`/`OK`, outcome `complete`);
  - a second merchant with its own case.
- **Application backup:** `pg_dump -Fc` of a 10,042,391-byte database gave a **104,957-byte dump** with 126 archive entries, in 0.10 s.
- **Restore:** with `pg_restore --exit-on-error --single-transaction --no-owner` into a fresh `risklens_restored` on the other server, in **0.19 s**.
- **Restore safety checks:**
  - a second restore into the now non-empty database was refused (28 relations found), and pg_restore never ran;
  - a dump truncated to half its size failed (pg_restore exit 1, "could not read from input file: end of file") and left 0 relations.
- **Fingerprints:** row count plus md5 of every row, for 14 tables (104 rows, including transactions, cases, audit, outbox, jobs, provider calls, analyst tables, `schema_migrations`, the retrieval index and rate-limit counters): **identical** between source and restored.
- **API on the restored database:** ready in 1.4 s. **26 checks over HTTP passed:**
  - readiness;
  - the case (status, version, disposition, analyst attribution, disposition time, decision and amount exactly as recorded);
  - the investigation (status, reason, full result, versions);
  - the audit record (payload and time);
  - the transaction;
  - merchant isolation: the other merchant gets 404 for the case and the investigation, the owner gets 404 for the other merchant's case, and each merchant reads its own;
  - an unauthenticated request gets 401.
- **Disposable ledger** (`drill-live`, created in throwaway databases on the drill's own servers):
  - historical carry-over of 12,345 recorded through `LiveBudget.carry_over`, plus one call reserved at 3,000 and settled `ok` at 1,000 + 200;
  - **dump 14,885 bytes; restored into a fresh database in 0.14 s;**
  - **17 checks passed:** limit 50,000, charged 13,545, reserved 0, remaining 36,455, 1 call, 0 unsettled, and the split by basis are identical; account, call and adjustment rows are identical; the call is still settled.
  - The restored triggers still refuse a charge decrease ("charged_tokens cannot decrease (13545 -> 13544)"), changing the settled call, deleting calls, updating the adjustment and `TRUNCATE`. Totals were unchanged after those attempts.
- **Clean-up:** the drill's containers, network and dumps were removed (0 left). The development database, the real `risklens_ledger` and other Docker projects were not touched. Results were kept in a private temporary directory: `summary.json`, `*-expected.json`, `*-verify.json`, fingerprints and logs; no credentials.

**Finding (pre-existing; not changed here):** updating `ledger_adjustments` is refused, but with the wrong message, `record "old" has no field "settled"`, instead of "adjustments are append-only". In `ledger_guard()`, PL/pgSQL evaluates `TG_TABLE_NAME = 'ledger_calls' AND OLD.settled` in full, also for adjustment rows, which have no `settled` column. The protection holds, before and after restore, but the message misleads. A fix needs a ledger migration (nested `IF`), which would change the real ledger's schema when applied, so it is left for a decision. The drill records the message it sees.

**Limitations:**
- Logical dumps only. There is no point-in-time recovery (WAL archiving) and no scheduled or off-host backups; anything after the last dump is lost, which is why the ledger must be reconciled (docs/OPERATIONS.md).
- The drill uses a small synthetic database, so the timings do not predict restore time for large data.
- Restores were verified on the same PostgreSQL major version (16) and image only.
- Dumps are not encrypted by the tooling; keep them in a private location.
- The drill verifies a restore into a fresh server's database; repointing the running Compose services at a restored database is documented but was not exercised against the development stack.

### 9. Container image scanning (2026-12-13, in the working tree, not committed)

**Images scanned:** RiskLens builds two images, each built and scanned once.
- **app** (`Dockerfile`): shared by `api`, `trainer`, `publisher`, `case-consumer`, `feature-worker`, `investigation-worker`, `live-investigation-test` and `live-evaluation`.
- **db** (`db/Dockerfile`): used by `db`.
- **Not scanned:** third-party images (Kafka, Redis, Dex, Prometheus, Grafana, Jaeger), which are pulled, not built.

**What was added:**
- **`scripts/image_scan.sh`:** builds under isolated `risklens-scan/*` tags with `--pull` and never pushes. Trivy runs from its official image, pinned by version and digest. One JSON scan per image, plus a table rendered from it.
- **`scripts/image_scan_policy.py`:** the policy (chosen, as the spec names none): fail on fixable HIGH/CRITICAL with exit 2; report unfixed HIGH/CRITICAL separately; build, scanner and database errors exit 1.
- **CI job `image-scan`:** writes the job summary and uploads the report even on failure (`actions/upload-artifact` pinned to commit `cf430e03…`, v7.0.2).
- **`tests/test_image_scan_policy.py`:** 6 tests.
- **Optional image overrides for the recovery drill.**
- The `dependency-audit` job (pip-audit, npm audit) is unchanged.

**Scanner:** Trivy 0.77.0 (released 2026-12-01), image `aquasec/trivy:0.77.0@sha256:6c905f47039c…`; vulnerability DB schema v2, updated 2026-12-13 01:11 UTC. **Scan date:** 2026-12-13 03:25–03:31 UTC, on an arm64 Docker Desktop host. The CI runner is amd64; package sets match, but results there may differ slightly.

| Image | Baseline: fixable / unfixed HIGH+CRITICAL | After the package updates | After rebuilding gosu (final) |
|---|---|---|---|
| app (Debian 13.8, Python 3.12.16) | 9 / 47 | **0** / 47 | **0** / 47 (all HIGH; 11 distinct CVEs) |
| db (Debian 12.15, PostgreSQL 16.16, pgvector 0.8.7) | 46 / 84 | 26 / 84 | **0** / 84 (81 HIGH, 3 CRITICAL; 33 distinct CVEs) |

**Final scan (2026-12-13 03:48 UTC, arm64):** `./scripts/image_scan.sh` built and scanned both images and **exited 0** (policy result `pass`).
**amd64 (CI's architecture), built locally under emulation:** `risklens-scan/app:amd64` and `risklens-scan/db:amd64` scanned with the same policy, **0 fixable / 47 and 0 fixable / 84, exit 0**. The images are amd64, and the scan confirmed `stdlib v1.27.5` in `gosu`. The amd64 app image runs Python 3.12.16 with the patched glibc and OpenSSL, and its key imports work. Neither the CI job itself nor the backend suite inside the amd64 app image has run on a real amd64 host yet: that awaits the first CI run.

A rebuild with freshly pulled base images gave the same baseline: upstream had not yet shipped the fixed packages.

**Fixed with narrow `apt-get install --only-upgrade` lines** (Debian security updates for the named packages only; each Dockerfile comment lists the CVEs):
- **app:**
  - glibc `2.41-12+deb13u5` → `deb13u6` (CVE-2026-136270);
  - OpenSSL `3.5.9-1~deb13u1` → `3.5.10-1~deb13u1` (`libssl3t64`, `openssl`, `openssl-provider-legacy`; CVE-2026-107494, CVE-2026-124709);
  - `libzstd1` → `1.5.7+dfsg-1+deb13u1` (CVE-2026-124851).
- **db:**
  - util-linux family `2.38.1-5+deb12u3` → `deb12u4` (CVE-2026-53613);
  - glibc `2.36-9+deb12u14` → `deb12u15` (CVE-2026-136270);
  - PAM `1.5.2-6+deb12u2` → `deb12u3` (CVE-2025-6020);
  - zstd → `1.5.4+dfsg2-5+deb12u1` (CVE-2026-124851);
  - zlib → `1:1.2.13.dfsg-1+deb12u1` (CVE-2026-85091).

**gosu rebuilt from source (db image).**
- **Why:** the stock `postgres:16-bookworm` ships the official gosu **1.20** (`1.20 (go1.24.6 on linux/arm64; gc)`), which is also the latest official release (2026-10-25). An official binary therefore cannot clear the 26 Go standard-library findings, which are fixed in Go 1.24.11–1.27.3; the tightest is CVE-2026-111943, fixed in 1.26.10 and 1.27.3.
- **How:** `db/Dockerfile` now has a build stage that compiles the same upstream source:
  - **source:** tag 1.20 = commit `29b939aa5bd4dc588af765b8248f6e39150d2565`, GitHub tarball SHA-256 `2b70da8a5480…` (identical across two downloads);
  - **dependencies:** `moby/sys/user` v0.4.1 and `golang.org/x/sys` v0.1.0, checked by `go mod verify` against `go.sum`;
  - **toolchain:** Go **1.27.5**, the newest supported release, from `golang:1.27.5-bookworm@sha256:d4287285…` (multi-architecture digest), with `GOTOOLCHAIN=local`, `-mod=readonly` and upstream's flags (`CGO_ENABLED=0 -trimpath -ldflags '-d -w'`).
- **The binary:** static ("not a dynamic executable"); build info `go1.27.5`; `gosu --version` gives `1.20 (go1.27.5 on linux/arm64; gc)` (amd64: `… on linux/amd64`); arm64 SHA-256 `2d4e44c2…`.
  - The main module shows `(devel)`: upstream embeds `v1.20.0` with a fake-git shim; `--version` is unaffected.
  - Go 1.27 applies `go 1.20` compatibility settings (`DefaultGODEBUG`) because upstream's `go.mod` says `go 1.20`, as upstream's own build does. These are runtime defaults gosu does not use; the security fixes are compiled in.
- **Final image:** only the binary is copied, over the stock path, and the compiler is not in it.
  - `docker-entrypoint.sh` is byte-identical to the stock image's (`48647812…`), including `exec gosu postgres`.
  - Image config is unchanged: entrypoint `docker-entrypoint.sh`, command `postgres`, no `USER`.
  - PostgreSQL 16.16 and pgvector 0.8.7 are unchanged.
- **Trivy:** `usr/local/bin/gosu` now lists `stdlib v1.27.5` with 0 vulnerabilities.
- **Startup checks on disposable volumes** (`scripts/db_image_check.sh`, new): 12 of 12 passed on arm64, and 12 of 12 on amd64 under emulation (with an amd64 build of the committed previous `db/Dockerfile` as the "previous image").
  - **Fresh initialization:** the stock entrypoint ran initdb; pgvector 0.8.7.
  - **Data created by the previous image:** 5,000 rows with an identical ordered checksum; collation version 2.36 stored and actual; `amcheck` consistent; no collation warning.
  - **Privilege drop:** PID 1 and all 6 PostgreSQL processes run as uid 999 (`postgres`).
  - **Shutdown:** exit 0 with "database system is shut down", then a restart without crash recovery.
  - Containers and volumes were removed (0 left).
- **Recovery drill on the replacement db image** (with the new app image): passed. Restore in 0.18 s, non-empty destination refused, truncated dump failed cleanly, 14 identical fingerprints, 26 application checks over HTTP and 17 ledger checks.
- **Housekeeping:** the amd64 build left the local `python:3.12-slim` tag missing, so it was pulled again; `python:3.12-slim`, `postgres:16-bookworm` and `golang:1.27.5-bookworm` are back to arm64. The development containers and volumes were not touched.

**Checks of the updated images:**
- **Backend suite inside the new app image:** 307 passed, 1 skipped (the paid live test).
- **Recovery drill on both new images:** passed (restore, 14 identical fingerprints, 26 application checks over HTTP, 17 ledger checks).
- **Upgrade check:** a volume initialized by the current db image started under the new one. Stored and actual collation version 2.36, no warnings, a 2,000-row text index consistent under `amcheck`, pgvector 0.8.7.
- **Failure policy** (verified before the gosu rebuild, while qualifying findings were present):
  - the full scan exited **2**; after the rebuild, scanning the stock `postgres:16-bookworm` (original gosu) still exits **2** (46 fixable: the 26 gosu findings plus the 20 Debian package findings our Dockerfile upgrades), so the failure path is re-confirmed;
  - scanning only the app image exits **0**;
  - a missing image exits **1** (scanner error);
  - an unreachable vulnerability-DB repository with an empty cache exits **1** ("failed to download vulnerability DB");
  - a `summary.md` saying ERROR or FAIL is written in each failing case;
  - `test_image_scan_policy.py`: 6 passed (fixable gives 2, unfixed-only gives 0, missing or invalid report gives 1, duplicates across targets counted once, older reports without `Status`).
- `ruff check .`: clean.

**Remaining findings:**
- **Fixable but not fixed: none.** Both images pass the policy. Resolved by the gosu rebuild above (formerly: 26 Go standard-library CVEs, 25 HIGH and 1 CRITICAL CVE-2025-68121, in `usr/local/bin/gosu` built with Go 1.24.6).
- **Unfixed, reported:**
  - **app:** 47 HIGH, mostly util-linux family packages and `libsqlite3-0`, status `affected` (no Debian fix yet).
  - **db:** 84, including CRITICAL CVE-2025-7458 (`libsqlite3-0`, affected), CVE-2026-6653 (`libxml2`, fix deferred) and CVE-2023-45853 (`zlib1g`, will not fix by Debian). Most of the rest are in Kerberos libraries (14 CVEs × 4 packages) and `libxml2`.
- No exclusions or ignore file are used.

**Not done:**
- The CI job has not run on GitHub yet. It was verified locally with the same script, on arm64 natively and on amd64 under emulation.
- The rebuilt gosu now has to be refreshed by us when Go or gosu publish fixes (docs/OPERATIONS.md, "Refreshing gosu"); the scan reports it when needed.
- Third-party images are not scanned.
- Base images are referenced by tag, not digest, so results can change when upstream republishes.
- The development stack still runs the previous images until it is rebuilt.

### 10. Model promotion and rollback (2026-12-13, in the working tree, not committed)

Spec item 5 asks for "a model promotion/rollback procedure" and to "use shadow scoring to evaluate changes". The procedure is done. Shadow evaluation of a candidate on live traffic was added afterwards (section 11).

**What exists now** (reusing versioned bundles under `artifacts/models/`, `MODEL_BUNDLE_PATH` and an API recreate):
- **`GET /health/model`:** which bundle the process serves (status, version, identity hash, thresholds, Isolation Forest mode). `ModelService.describe()` provides it.
- **`scripts/model_promote.py`:**
  - `validate`: the API's startup code with `MODEL_REQUIRED=true`;
  - `status` / `verify`: read `/health/model`;
  - `record` / `previous`: an append-only promotion log, from which rollback undoes the latest promotion still in effect.
- **`scripts/model_promote.sh`** (`status | validate | promote | rollback`): refuses an invalid candidate before touching the API; deploys with `MODEL_BUNDLE_PATH=<dir> docker compose up -d --wait api`; verifies the served version; restores the previous bundle automatically if verification fails; warns when `.env` would revert the choice on a later `docker compose up`. It never edits `.env`.
- **`scripts/model_promotion_drill.sh`** with `scripts/model_promotion_drill.py`: the drill below.
- **Unchanged:** the rules-only default (no bundle means `MODEL_NOT_CONFIGURED`) and Isolation Forest shadow mode (`anomaly_policy_enabled=false` on every scored decision).

**Drill** (`./scripts/model_promotion_drill.sh`, 2026-12-13 04:05 UTC; a second full run also passed):
- **Setup:**
  - a disposable Compose project `risklens-promo-<id>` (its own db and API containers, network and data volume, API on a free port);
  - the real `scripts/model_promote.sh`;
  - two disposable bundles built with the test recipe (seeds 11 and 22), plus two invalid candidates derived from B: one tampered artifact and one with a different feature schema;
  - each stage submits a fresh transaction through `POST /v1/transactions`.

| Stage | Command (exit, wall time; measured outage) | Transaction: model status / version | Fraud probability | Anomaly score (shadow) |
|---|---|---|---|---|
| 0, default | none | unavailable, `MODEL_NOT_CONFIGURED` | — | — |
| 1 | `promote bundle-a` (0, 10.3 s; 2.80 s) | scored / `drill-model-a-<id>` | 0.99787 | 0.7117 |
| 2 | `promote bundle-b` (0, 9.8 s; 2.57 s) | scored / `drill-model-b-<id>` | 0.99826 | 0.6647 |
| 3 | `rollback` (0, 9.6 s; 2.58 s) | scored / `drill-model-a-<id>` | 0.99787 | 0.7117 |
| invalid | `promote invalid-checksum` (1, 2.0 s; 0 s) | scored / `drill-model-a-<id>` | 0.99787 | 0.7117 |
| invalid | `promote invalid-schema` (1, 1.8 s; 0 s) | scored / `drill-model-a-<id>` | 0.99787 | 0.7117 |

- **Verification at each stage:** `/health/model` reported the expected version after every switch (rules-only at stage 0). The promotion log recorded `rules-only → A`, `A → B` and a rollback `B → A`.
- **Reread after rollback:** the three stage 1–3 transactions were reread through `GET /v1/transactions/{id}` and from SQL. Their stored decisions (model version, fraud probability, anomaly score, threshold and reasons) are **identical** to the original responses: B's transaction still shows B after the rollback.
- **Invalid candidates:** both were **refused before the API was touched**, with clear reasons:
  - `INVALID candidate …/invalid-checksum: ValueError: Checksum mismatch for artifact xgboost; refusing to load`;
  - `INVALID candidate …/invalid-schema: BundleValidationError: Bundle feature schema does not match the serving contract`;
  - each followed by `REFUSED: … The API was not touched; it still serves drill-model-a-<id>`.

  In both cases the API container was not recreated (same ID and start time), `/health/model` still reported A, and the next transaction was **scored by A** (status `scored`, A's version and probability). That is checked on the persisted decision, not only on API health.
- **Downtime:** each successful switch recreates the API container. Readiness polls every 0.1 s failed for 2.6–2.8 s (longest gap) per switch; a refused candidate caused no outage.
- **Clean-up:** the project, its image, volume and bundle directories were removed (0 left). The development stack, `artifacts/models` (two bundles unchanged) and the live ledger were not touched.

**Tests:**
- `tests/test_model_promotion.py` (10 new): `/health/model` for rules-only, a loaded bundle and a load failure; `validate` for a valid bundle and for checksum, schema, missing-threshold and missing-directory failures; `verify` (a mismatch and `MODEL_LOAD_FAILED` are not "rules-only"); `previous` undoing promotions in order down to rules-only.
- With the existing model tests (`test_scoring`, `test_api_models`, `test_model_policy`, `test_ml_pipeline`): 54 passed.
- `ruff check .`: clean.
- **Full backend suite: 323 passed, 1 skipped** (the disabled paid live test) in 62.0 s; it includes the image-scan policy tests from section 9.

**Limitations:**
- **No zero-downtime switch:** about 3 s of unavailability per promotion; clients retry.
- **Shadow evaluation of a candidate on live traffic:** added in section 11.
- **The deployed choice persists only once `.env` is updated:** the script warns but does not edit `.env`.
- **The drill bundles are tiny synthetic models,** not fraud models; the drill exercises the mechanism, not model quality.
- **Not exercised against the development API:** the procedure was not run against the development API or its bundles.

### 11. Candidate shadow scoring (2026-12-13, in the working tree, not committed)

This completes spec item 5's "use shadow scoring to evaluate changes". It reuses the scorer, `load_serving_bundle`, the decision snapshot and the promotion drill.

**Behaviour:**
- **Enabling:** `MODEL_CANDIDATE_BUNDLE_PATH`, unset by default and passed through Compose like `MODEL_BUNDLE_PATH`, loads a candidate with the serving checks.
- **Same snapshot:** for each transaction the serving model scores, the candidate scores the **same `features` dict and `feature_as_of`**, right after they are computed. The result goes to the new column `transactions.candidate_assessment` (migration 015; `NULL` for every earlier transaction and whenever no candidate is configured):
  - status, version, scores and the candidate's own threshold;
  - `features_sha256` and `latency_ms`;
  - `would_decide` (the same rules plus the candidate's threshold) and `agrees`.
- **The decision is untouched:** decision, response, audit record and outbox event are built exactly as before from the rules and the serving assessment. Replays return the stored decision.
- **Isolation:** load failures (`CANDIDATE_LOAD_FAILED`, which never raises, even with `MODEL_REQUIRED=true`) and scoring failures (`CANDIDATE_SCORING_ERROR`) are caught, recorded per transaction, counted, logged, shown in `GET /health/model` (`candidate.counts`, `last_error`) and in `risklens_candidate_scores_total{status}`.
- **Tools:** `scripts/model_promote.sh shadow <dir> | shadow-off | shadow-report`.
  - `shadow` validates first and keeps the serving bundle.
  - `shadow-report` lists paired scores, disagreements, failures, latency, and checks each candidate fingerprint against the outbox event's `model_features`.
- **Tests:** `tests/conftest.py`'s test-bundle recipe gained an optional `label_minor` (default unchanged), so tests and the drill can build a candidate that genuinely disagrees.

**Drill** (`./scripts/model_promotion_drill.sh`, extended; final run 2026-12-13 04:39 UTC passed, as did the previous run at 04:35):
- **Bundles:** A serves (label boundary 50,000); B shadows (boundary 90,000; both thresholds 0.5).
- **Enabling:** `shadow bundle-b` recreated the API with A still serving (measured outage 2.78 s); `/health/model` showed A serving and B loaded as candidate.

| Transactions | Decision (by A) | A probability | B probability | B would | Agrees |
|---|---|---|---|---|---|
| 30,000 × 2, plus 21 latency-batch transactions at 30,000 | allow | 0.0056 | 0.0032 | allow | yes |
| 75,000 × 2 (opposite sides of 0.5) | **review** (`MODEL_FRAUD_SCORE_REVIEW`) | 0.9979 | 0.0032 | allow | **no** |
| 150,000 × 2 (rule review) | review (`AMOUNT_REVIEW_THRESHOLD`) | 0.9979 | 0.9972 | review | yes |

- **Report:** 27 pairs, all `scored` by both, and **27 of 27 with identical feature fingerprints** (candidate `features_sha256` equals the hash of the outbox event's `model_features`).
- **Disagreements:** **2**, both at 75,000. In both, the decision is what A's own policy gives, so B could not change it.
- **Candidate failures:**
  - **Invalid candidate (tampered bundle):** the wrapper refused it (`REFUSED`, exit 1). Loaded directly by the API, as a misconfiguration would, `/health/model` showed `candidate: unavailable / CANDIDATE_LOAD_FAILED: ValueError: Checksum mismatch for artifact xgboost`. The next transaction was **still scored by A and stored**, with candidate record `unavailable / CANDIDATE_LOAD_FAILED`.
  - **Candidate that loads but fails when scoring:** a valid copy of B (`…-faulty`) made to raise on every request-time score by a **drill-only** `sitecustomize` hook, mounted into the drill's API through a Compose override; no application code was changed for this. It loaded; both transactions were **scored by A and stored** (decision `review`) with candidate record `error / CANDIDATE_SCORING_ERROR`. `/health/model` showed `counts.error = 2` and `last_error: RuntimeError: drill fault injection: candidate inference failed`.
- **`shadow-off`:** the next transaction was scored by A with `candidate_assessment` `NULL`.
- **Overhead:**
  - candidate scoring took **0.65 ms and 0.87 ms median** (max 5.0 and 9.0 ms) over 27 transactions in the two runs;
  - client-side request latency (20 sequential requests after a warm-up) was 3.50 vs 3.38 ms and 4.28 vs 3.00 ms median, with vs without the candidate. Differences that small at this sample size are noise-level, so this is a behaviour check, not a performance measurement;
  - each enable or disable recreates the API (2.3–3.1 s of unavailability measured).
- **Unchanged parts of the drill also passed:** A → B → A promotions, the reread, and the refused invalid promotions. The drill's project, image, bundles, hook and override were removed (0 left); the development stack, `artifacts/models` and the live ledger were not touched.

**Tests:**
- `tests/test_candidate_shadow.py`, 8 new:
  - disabled by default, recording nothing;
  - same snapshot (fingerprint and `feature_as_of`) with B unable to change a review;
  - the decision identical with and without a candidate;
  - rule reviews unaffected;
  - an invalid candidate isolated and visible (also with `MODEL_REQUIRED=true`);
  - a scoring failure isolated and visible;
  - a replay returning the original result after the candidate changed;
  - not scored without a serving snapshot.
- Focused regression run (candidate, promotion, scoring, model API, policy, API, validation): 80 passed.
- `ruff check .`: clean.
- **Full backend suite: 331 passed, 1 skipped** (the disabled paid live test) in 58.7 s.

**Limitations:**
- The candidate is scored only when the serving model produced a feature snapshot, so a first model cannot be shadowed from a rules-only deployment.
- Counts in `/health/model` are per process and reset on restart; the durable record is the column.
- Shadow scoring adds a small synchronous cost to each scored request.
- The drill models are tiny synthetic bundles, and the comparison covers 27 transactions; it shows the mechanism, not candidate quality.
- No automated promotion decision is derived from the report.

### 12. Sustained load and recovery (2026-12-13, in the working tree, not committed)

Spec item 3: "Run sustained load with published workload and hardware details. Measure p50/p95/p99 and client dispatch lateness." **The harness is done, was verified with two smoke runs, and one 30-minute sustained run (run `1d61c893`, 2026-12-13 05:28–06:02 UTC) passed every harness criterion** with rules-only scoring and the fake investigation provider. The results are below, under "Sustained run 1d61c893". 48 requests/s is the tested load, not a measured capacity.

**What was built** (extending the reliability harness):
- `MODE=sustained` in `scripts/reliability_check.sh`, with the same disposable stack, resource guard, per-run names and clean-up, plus:
  - the HTTP rate limiter left on, and 4 merchants;
  - a gate refusing `STEADY_SECONDS` > 120 unless `SUSTAINED_APPROVED_HOST=1`;
  - a timed pause of the case consumer;
  - diagnostics capture on timeout or failure;
  - a mid-run `docker stats` snapshot.
- `scripts/sustained_load.py`:
  - an open-loop fixed schedule that records dispatch lateness and latency per request kind;
  - a 1 s sampler (outbox backlog, cases behind, the case consumer's processing backlog, Kafka committed lag for both groups, investigation queue depth);
  - separate steady-state and recovery windows, and pass criteria;
  - `verify-jobs`.
- `RELIABILITY_IMAGE` selects an image built from the working tree, so the development image is not touched.
- `tests/test_sustained_load.py`, 7 tests: the schedule's exact offered rate and mix, a healthy run passing, each failure caught by its own criterion, and `QUEUE_FULL` counted as expected while other errors count as unexpected.
- **Two bugs found and fixed while building it:**
  - float drift in the schedule added one slot per merchant;
  - the first catch-up metric used 5 s windows starting after the resume, which missed the burst entirely and understated recovery as 43.8 events/s.

**Workload** (defined before the runs; the spec gives no numeric target):
- 4 merchants × 12 requests/s = **48 requests/s offered**, open loop. That is 60% of the rate limit of 1,200 per 60 s per merchant.
- Mix: 84% new transactions, 5% idempotent retries, 10% reads, 1% investigation requests (20% repeats).
- 32 client threads, 10 s timeout.
- Rules-only scoring with PostgreSQL features, API pool 5, one uvicorn worker, fake investigation worker (concurrency 2).
- Smoke phases: 15 s warm-up, **60 s steady state**, case consumer paused 15 s, 45 s recovery, then drain.
- Pass criteria: as listed in docs/OPERATIONS.md, "Sustained load and recovery".

**Host:** Apple M5 Pro, 15 CPUs; Docker Desktop VM with 15 CPUs and 7.7 GiB (8,318,844,928 bytes), shared with other projects. At the guard checks the host 1-minute load was 2.7–3.8 and Docker memory 36%. Mid-steady, the API used 8.7–11.3% CPU and 65 MiB, and Kafka 505 MiB.

**Smoke results, run 2** (2026-12-13 05:08 UTC, final driver; run 1 at 05:04 gave the same figures within noise and also passed):

| Measure | Steady state (60 s) | Recovery (consumer paused 15 s, then 45 s) |
|---|---|---|
| Offered / achieved requests/s | 48.0 / **48.0** (6,480 scheduled, 6,480 completed overall) | 48 / 48 |
| New transactions | 2,412 × 201; p50 / p95 / p99 / max **3.2 / 6.5 / 13.5 / 52 ms** | 2,461 × 201; 3.1 / 6.0 / 10.6 / 55 ms |
| Idempotent retries | 135 × 200 (replays); p99 11.0 ms | — |
| Reads | 305 × 200; p99 13.6 ms | — |
| Investigation requests | 29: 20 × 202 new, 9 × 200 existing; p99 10.7 ms | — |
| Dispatch lateness (client) | p50 0.38 / p95 3.1 / p99 **4.6 ms** (max 13.8 ms overall) | — |
| Timeouts / unexpected / expected refusals / 429 | 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 |
| Outbox unpublished (max / mean) | 10 / 3.8 | — |
| Case consumer processing backlog (max / mean) | 10 / 0.6, no upward trend (first-third mean 0.8, last 0.2) | peak **601** |
| Kafka committed lag (max), case / feature group | 9 / 8 | case group peak 605 |
| Case consumer throughput | 40 events/s (equal to inflow; not capacity) | **631 events/s** in the first second after resume |
| Time from resume to caught up | — | processing **1.0 s**; committed lag **5.0 s** |
| Investigation queue (max waiting) | 1 | — |

- **After traffic:** drained in 1.0 s, 0 dead letters, 0 service restarts, and no warnings or errors in the service logs.
- **Reconciliation:**
  - `verify`: 5,474 accepted keys, 5,474 transactions (at most one per key, 0 missing), 5,474 decision events (all published, 0 redeliveries on the topic), 845 cases for 845 review/block decisions, case consumer processed 5,474, 0 dead letters.
  - `verify-jobs`: 72 investigation requests, 54 new and 18 repeats; 54 jobs, one per case; every returned job ID exists; repeats got the same job; all 54 completed after 1 attempt.
- **Accounting:** retries 135 (all replayed); expected refusals 0; unexpected errors 0; dead letters 0.

**How to read this:**
- Throughput equals the offered 48 requests/s because the load is open-loop at that rate. It is what was observed at that load on this shared VM, not capacity.
- The 631 events/s is a one-second catch-up burst on a 601-event backlog, so it is a lower bound on the consumer's processing rate here, not a sustained figure. Throughput with the asynchronous commits was not separately measured at a higher sustained inflow.
- The committed lag trails processing by up to about 5 s because offsets are committed asynchronously. Both are reported.

**Regression:** `ruff check .` clean; **full backend suite 338 passed, 1 skipped** (the disabled paid live test), including the 7 new tests. The existing reliability phases are unchanged: the default `MODE` is still `reliability`, with the limiter off and two merchants.

#### Sustained run 1d61c893 (2026-12-13, 05:28:49–06:02:44 UTC)

Documented from the run's saved results (`sustained.json`, `sustained-samples.json`, `verify.json`, `verify-jobs.json`, `pause.json`, `stats-steady.txt`, `service-logs.txt`, `events.log`). It was not rerun.

**Command:** `SUSTAINED_APPROVED_HOST=1 MODE=sustained RELIABILITY_IMAGE=risklens-rel/api:local WARMUP_SECONDS=60 STEADY_SECONDS=1800 PAUSE_SECONDS=30 RECOVERY_SECONDS=120 ./scripts/reliability_check.sh`. A 1,800 s steady state cannot start without `SUSTAINED_APPROVED_HOST=1`. The driver was bounded at 2,310 s. Exit code 0.

**Host** (as logged by the run): Apple M5 Pro, 15 CPUs; Docker Desktop VM with 15 CPUs and 8,318,844,928 bytes (7.7 GiB). This is the same machine as the smoke runs. At the start guard the host 1-minute load was 3.73 (limit 15) and Docker memory was 37% (limit 85%). Other activity on the host during the run was not recorded.

**Workload:**
- 4 merchants × 12 requests/s = **48 requests/s offered**, open loop, seed 11.
- Mix: 84% new transactions, 5% retries, 10% reads, 1% investigation requests.
- 32 client threads, 10 s timeout.
- Rate limiter on (1,200 per 60 s per merchant).
- Rules-only scoring, API pool 5, one uvicorn worker, fake investigation provider (`fake-heuristic-v1`, `live=False`, concurrency 2).
- Phases: 60 s warm-up, **1,800 s steady state**, case consumer paused 30.1 s while traffic continued, then 120 s more of recovery, then drain.

**Request counts.** The steady-state figures and the whole-run figures are different windows:

| Window | Duration | Requests (scheduled = completed) | Achieved rate |
|---|---|---|---|
| **Steady state** | 1,800 s | **86,400**: 72,636 new transactions, 4,234 retries, 8,670 reads, 860 investigation requests | **48.0 requests/s** |
| All phases (warm-up + steady + pause + recovery) | 2,010 s | **96,480** | 48.0 requests/s |

**Steady-state results (1,800 s):**

| Measure | Result |
|---|---|
| New transactions | 72,636, all 201; p50 / p95 / p99 **3.25 / 6.66 / 12.56 ms**, max 588 ms |
| Retries | 4,234, all 200 (replayed); p99 10.5 ms |
| Reads | 8,670, all 200; p99 20.1 ms |
| Investigation requests | 860: 686 × 202 new, 174 × 200 existing; p99 16.7 ms |
| Dispatch lateness (client) | p50 0.46 / p95 4.12 / p99 7.52 ms. The whole-run maximum was 509 ms. |
| Timeouts / unexpected / expected refusals / 429 | 0 / 0 / 0 / 0, across all phases |
| Outbox unpublished (max / mean) | 10 / 4.3 |
| Case consumer processing backlog (max / mean) | 10 / 0.3; first-third mean 0.4, last-third mean 0.3 (no upward trend) |
| Kafka committed lag, max (case / feature group) | 9 / 9 |
| Investigation queue (max waiting) | 3 |
| Case consumer rate | mean 40.3 events/s, matching the inflow (not capacity) |
| Mid-steady resources (one `docker stats` snapshot) | API 8.75% CPU, 68.6 MiB; PostgreSQL 14.2%, 211 MiB; Kafka 4.6%, 514 MiB |

The latency figures are client-measured response times for successful requests. The response-time maximums of 0.35–0.59 s are single outliers; p99 stayed at or below 20 ms for every request kind.

**Recovery.** The case consumer was paused at 06:00:02 for 30.1 s while traffic continued.
- **Backlog:** peak processing backlog **1,203 events**, and the same peak in committed lag. The peak was reached 29.8 s after the pause started. Cases behind peaked at 174.
- **Catch-up:** up to 1,249 events/s in a single second after the resume. That is a one-second burst, not a sustained rate.
- **Time from resume to caught up:** processing **0.7 s**; Kafka committed lag **9.7 s**. Offsets are committed asynchronously, so the committed lag trails processing.
- **Requests from the pause start to the end of traffic (150 s):** 6,058 new transactions, all 201; p50 / p95 / p99 3.27 / 7.07 / 12.37 ms, max 127 ms.

**After traffic:** drained in 2.0 s, 0 dead letters, 0 restarts of any service, and no warnings or errors in the API, publisher, case consumer, feature worker or investigation worker logs.

**Final reconciliation** (whole run, all phases):
- **`verify`:**
  - 81,125 transaction keys submitted and accepted; 81,125 transactions stored, at most one per key; 0 accepted but missing; 0 stored without an accepted response.
  - Outbox: 81,125 events for 81,125 transactions, 0 unpublished. Decision topic: 81,125 messages, all distinct, 0 redeliveries.
  - 12,142 cases for the 12,142 transactions that needed one.
  - The case consumer processed 81,125 events; 0 dead letters.
- **`verify-jobs`:** 963 investigation requests: 768 new and 195 repeats, 0 refused. 768 jobs for 768 cases, at most one per case. 0 returned job IDs missing, and no case returned more than one job ID. All 768 completed after one attempt.

**Criteria:** all 10 harness criteria passed:
- achieved ≥ 95% of offered;
- no unexpected responses or timeouts;
- no 429s;
- dispatch lateness p99 ≤ 100 ms;
- transaction p99 ≤ 250 ms;
- steady backlog bounded;
- no upward lag trend;
- caught up within 60 s of resume;
- drained after traffic;
- no dead letters.

The run used rules-only scoring and the fake provider, so it says nothing about model-bundle scoring latency or a live LLM provider.

**Unmeasured in this run** (absent from the artifacts):
- Memory and CPU over time: there is only one mid-steady `docker stats` snapshot, so memory growth across the 30 minutes was not measured.
- Pool usage (connections in use or waiting): not sampled.
- Server-side request latency: only client-side figures were recorded.
- Host load and other host activity after the start guard.

**Pending, and not claimed:**
- A repeat of the sustained run, to show the results are stable across runs.
- Long-run behaviour beyond 30 minutes: memory growth, connection or pool exhaustion over time, rate-limit window boundaries at higher rates.
- Higher offered rates or a search for capacity.
- Scoring with a model bundle (the runs were rules-only).
- More than one API worker.
- The pause of a worker rather than the case consumer.
- Clock skew between the host (pause timestamps) and the driver container (sample timestamps); on Docker Desktop they share the host clock, but this is not verified.

### Verification commands and results (2026-12-01)

- **Backend (local CI replica: fresh pgvector PostgreSQL, Kafka 4.1.1, Redis 8.2.3):** `ruff check .` clean; **270 passed, 1 skipped** (the disabled paid live test), 54.8 s.
- **Dashboard:** typecheck, lint, **44 tests** and the production build pass.
- **Browser:** `scripts/dashboard_e2e.sh` with Dex sign-in, **5 passed**.
- **Dependency scans:** `pip-audit` on `requirements-dev.lock`: no known vulnerabilities. `npm audit --audit-level=high`: 0 vulnerabilities. Both are now a CI job (`dependency-audit`); the backend and dashboard jobs run the new tests without changes. CI makes no paid calls.
- **Development database:** migrations 011 and 012 applied. The checksums of transactions, cases, jobs, audit records and outbox are identical before and after, and identical to the Phase 6 checkpoint snapshot. The API and investigation worker were rebuilt and recreated (worker `fake`).
- **Live ledger:** 66,548 charged, 0 reserved, 18,452 of 85,000 remaining, 6 calls (unchanged).

### Remaining Phase 7 gaps (not done; not claimed)

- **Phase 7 specification items not done:**
  - PostgreSQL connection pooling: done for the API (section 5); not configurable, no connection check on borrow, not load-tested;
  - request size limits and per-merchant API rate limits: done (section 6); investigation job backpressure: done (section 7); worker concurrency is bounded by the existing `INVESTIGATION_WORKER_CONCURRENCY`;
  - sustained load: done at the tested load of 48 requests/s (section 12, run `1d61c893`: 30-minute steady state, all criteria passed, rules-only scoring, fake provider); higher rates, model scoring and multiple workers not measured;
  - backup/restore verification: done as a repeatable drill (section 8); no point-in-time recovery or scheduled backups;
  - container image scanning: done (section 9); both images pass (0 fixable HIGH/CRITICAL); unfixed findings reported;
  - a model promotion/rollback procedure: done with a drill (section 10); candidate shadow scoring: done (section 11);
  - a final runbook, limitations section and demo script.
- **Analyst sign-in:**
  - verified only with Dex locally;
  - no HTTPS deployment, no provider-side single logout, no admin UI for memberships;
  - expired sessions are never purged (documented manual cleanup).
- **Coordinator-loss recreation:** unit-tested only, because the real condition did not recur in the final runs.
- **Throughput change from async commits:** they change the Phase 3 throughput figure (about 150 messages/s with synchronous commits), which has not been re-measured.
- **Streaming setup timeouts:** they can still occur when the broker is starved of CPU.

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

## Phase 6 reporting and evidence preservation (2026-12-01, offline)

No paid calls; the cap and the ledger are unchanged (66,548 charged, 0 reserved, 18,452 of 85,000 remaining; historical carry-over 38,851). The live run's recorded files were not modified (SHA-256 checked before and after).

**1. Run diagnostics are exported before cleanup** (`evaluation/diagnostics.py`, written to `<report>/diagnostics/`, git-ignored). One file per job: status, versions, usage, the action log with **exact tool arguments**, tool errors, **validation failures with the rejection message and the rejected output** (bounded to 4,000 characters), repairs (including responses with no usable tool call), every provider call with outcome, **finish reason** (migration 010 adds `provider_calls.finish_reason`), tokens, latency, reservation and charge, the ledger calls, and derived counts (initial requests, repairs, transport retries). Files are written atomically and refused if they contain any configured secret value. **If an export fails, the harness keeps every row of that run** (jobs, provider calls, checkpoints, cases, test ledgers) and prints a recovery note instead of deleting them. Tests: successful export (tool arguments, a rejected submission with its reason, finish reasons, per-call usage, counts), refusal when a secret value would be written (nothing written), and a failed export leaving the job and its provider calls in place.

**2. Usage wording.** Reports state that live tokens are provider-reported usage and fake-provider tokens are estimates (characters / 4), and show ledger charges and reservations separately from usage. Every attempted run is listed, including runs excluded from the comparison. The live run's report was corrected **without altering it**: `report.corrected.md` is regenerated from the recorded `report.json` with the corrected wording, and `ERRATA.md` lists the corrections (both in `artifacts/live-runs/2026-12-01-live-comparison/`).

**3. Historical gaps kept as gaps.** The baseline's two rejection reasons and ReAct's exact tool arguments were not retained and are not reconstructed; the 1,200-token first rejection is not treated as a confirmed truncation (see the corrected text in the live-run section below).

**4. Evaluation checks reviewed** (`checks-v2`; v1 results stay as recorded):
- The device/login/location statement was **not available to the model**: it is in no prompt or tool description and in none of the baseline's 22 evidence items; only the account-takeover playbook says it, and that playbook was not retrieved. Under v2 the check applies only when the model's context (system prompt, tool descriptions, retrieved evidence) mentions it: an unmentioned item is then an **answer omission** (fail); otherwise it is **not applicable: context not provided** (reported, not counted). The fake provider's missing-information text is fixed and always names this data, so the check was never really exercised offline.
- New check `absence_not_listed_as_conflict`: an unavailable item, such as a missing model score, is missing evidence, not conflicting evidence.
- Re-applied to the live run (`checks-v2.json`): baseline `missing_information_names_unstored_data` → not applicable (context not provided); `absence_not_listed_as_conflict` → **fails** on "No model score was available…"; ReAct still has no answer. Workflow checks were not re-applied (no action log).
- Tests: omission vs missing context vs mentioned; absence listed as conflict flagged, a genuine conflict and a missing score under missing information not flagged.

**5. Live result** (unchanged, restated): the baseline completed after 2 repairs; ReAct stopped before its fourth request because of the budget; the pair is not comparable and no relative quality or speed is claimed; ledger 66,548 charged, 0 reserved, 18,452 remaining under 85,000.

Also: a new freeze never overwrites an earlier manifest; `live_comparison_v1.json` stays as the record of the 2026-12-01 run and no longer matches the current code (as intended), so any future live run needs a new freeze (`live_comparison_v2`) and plan.

**Verification.** Backend, local CI replica: `ruff check .` clean; final run **242 passed, 1 skipped** (the paid live test), 0 warnings. Earlier runs in this step found and fixed (a) an exact-match test that did not expect the new diagnostic fields on actions and (b) a connection pool left open when a live worker refuses to start without a ledger (the ledger is now checked before the pool opens; the investigation, evaluation, tracing and metrics suites pass with unraisable-exception warnings treated as errors). One full run also failed `test_redis_source_fallbacks_are_explicit` (`stale_features` instead of `scored`); it passed alone and in the two later full runs. This is the same unexplained Phase 3 Redis/Kafka timing class, not demonstrated to be fixed. Offline evaluation run (`artifacts/evaluation/20261201T002416Z-fake/`): 39 diagnostics files exported (13 scenarios + 26 comparison runs), 0 export failures; `checks-v2` recorded; 13/13 comparable pairs. Dashboard browser journeys: 3 passed. Development database checksums unchanged after migration 010 and the image rebuilds; API rules-only with PostgreSQL features, metrics and tracing off; worker `fake`. The live ledger reads 66,548 charged, 0 reserved, 6 calls.

**Phase 6 checkpoint.** Ready for a documented checkpoint with broader live evaluation pending. Done and verified offline: isolated, tamper-resistant live-call ledger with the historical carry-over; held-out evaluation set and runner (workflow, retrieval, answers); fixed-evidence baseline vs ReAct comparison with outcome classes and comparability rules; diagnostics preserved before cleanup; optional tracing with sanitized export; Prometheus metrics with optional Prometheus/Grafana/Jaeger; one authorized live comparison (not comparable) recorded with errata. Pending, and not claimed: any comparable live evaluation (needs a new freeze and a budget decision; 18,452 tokens remain, below one ReAct investigation's measured peak need), an LLM-judge or independent human review of answers, hybrid retrieval or reranking (the held-out retrieval set shows weak paraphrase recall), long load tests, durable trace storage, and an explanation of the intermittent Redis/Kafka timing failures.

## live_comparison_v2 run (2026-12-13 01:52 UTC): one pair, comparable; a repeatability check

Exactly one authorized execution of the frozen v2 comparison, with cumulative cap 166,548 and at most $0.45 of additional spend. No rerun.

**Pre-run checks** (all matched; any mismatch would have stopped the run before a request was sent):
- **Code:** clean working tree at commit `8612deb`; `./scripts/live_plan.sh check` matched.
- **Ledger** (read-only): 66,548 charged, 0 reserved, 6 calls, 0 unsettled.
- **`.env.openai`:** only `INVESTIGATION_LIVE_TOKEN_BUDGET` changed, from 85,000 to 166,548. A hash of all other lines was identical before and after; mode stayed 600. The model and prices match the manifest, and no base URL is set.
- **Image:** `risklens-live-evaluation` was rebuilt, and its code, evaluation hashes and `checks-v2` match the manifest. It contains no `.env` files.
- **Runner gate:** passed (`live_verification`: manifest `live-comparison-v2`, ledger before 66,548 / 0).

**Result: both strategies completed, and the pair is comparable.**

| | Baseline | ReAct |
|---|---|---|
| Status / outcome class | completed / `completed` (outcome `complete`) | completed / `completed` (outcome `complete`) |
| Required-evidence coverage | 1.0 (22 items) | 1.0 (22 items) |
| Evidence | fixed plan, 4 tool calls | 4 tools chosen by the model; 20 items shared with the baseline, 2 different guidance chunks each |
| Provider calls | 2 (1 initial + 1 repair), 0 transport retries | 7 (5 initial + 2 repairs), 0 transport retries |
| Validation failures → repairs | `OUTPUT_TRUNCATED` (1,200-token output limit, finish reason `length`) | `OUTPUT_TRUNCATED` (round 5); then `INVALID_FINAL_OUTPUT` (round 6): 3 cited pattern IDs were missing from `evidence_references` |
| Actual tokens (provider-reported) | 10,686 input / 2,156 output (0 reasoning) | 29,607 input / 3,405 output (0 reasoning) |
| Ledger charged / sum of reservations | 12,842 / 48,952 | 33,012 / 146,825 |
| Latency | 11.5 s job (provider 6.5 s + 4.9 s) | 18.4 s job (provider 0.6–5.4 s per call) |
| `checks-v2` failures | none (1 not applicable: unstored-data context) | `absence_not_listed_as_conflict`: listed "model scoring was unavailable" as conflicting evidence (1 not applicable) |
| Estimated cost (standard prices, no cached-input discount) | $0.0177 | $0.0375 |

**Ledger after** (read-only): **112,402 charged (+45,854), 0 reserved, 15 calls (+9), 0 unsettled**; 54,146 remain under 166,548.
- All 9 calls were answered and charged their reported usage (input + output). There were no conservative full-reservation charges.
- The largest single reservation was 33,783. Peak need was 137,558, at ReAct request 7 (its second repair). A 130,000 cap would have refused that request before it was sent.
- **Estimated cost:** 40,293 input × $0.75 / 1M + 5,561 output × $4.50 / 1M = **$0.0552**. This is an estimate from provider-reported tokens at the verified standard prices; any cached-input discount would make it lower. The billed amount was not checked against the OpenAI dashboard.

**Compared with the plan and with v1:**
- **Path taken:** baseline 1 repair, ReAct 2 repairs. That falls between the planner's estimated paths (peak 121,703–145,179) and is covered by the frozen cap.
- **Reservations:** ReAct's first four matched the v1 live run exactly (10,101 / 12,838 / 16,557 / 21,078). In v1 the budget refused the 21,078 reservation; this time it fit.
- **Charges:** live charges again exceeded the planner's characters÷4 estimates for the large requests.

**What this shows and does not show:**
- **It is a repeatability check on one already-examined synthetic scenario,** with one execution and one model; it is not a fresh quality benchmark.
- **Both strategies produced validated, complete answers** with full required-evidence coverage. The baseline used fewer calls and tokens (12,842 against 33,012 charged) and less time. ReAct needed two repairs.
- **The `checks-v2` difference** (ReAct listing an unavailable score as conflicting evidence) comes from a check written after, and informed by, the v1 result. It is a diagnostic observation, not an independent quality measurement.
- **No claim is made about which strategy is better in general.** Checks are deterministic proxies by one author; there was no LLM judge and no independent review.

**Artifacts** (git-ignored):
- `artifacts/live-runs/2026-12-13-live-comparison-v2/`: report, both diagnostics, both snapshots, the manifest, the pre-run plan, `ledger_calls.csv` (calls 7–15) and the run log (secret scan: no matches).
- The same report is also in `artifacts/evaluation/20261213T015202Z-openai/`.

**State left:**
- `.env.openai` keeps `INVESTIGATION_LIVE_TOKEN_BUDGET=166548`.
- The runner now refuses any further v2 run, because the ledger (112,402) no longer matches the frozen 66,548.
- The development investigation worker uses the fake provider.

## live_comparison_v2: final checkpoint, frozen and planned offline (2026-12-12/13 UTC); ran once on 2026-12-13 (above)

**Purpose.** One baseline-then-ReAct pair on `susp-new-category-high-amount`, the scenario of the 2026-12-01 run. **This is a repeatability check, not a fresh quality benchmark:** the scenario has already been examined live and in review, and `checks-v2` was written after, and informed by, that result. Both strategies run on one case built once from the same data. The fixed baseline plan and ReAct's own tool choices can still retrieve different evidence; the report lists shared and strategy-only evidence (offline, all 22 items were shared). No OpenAI request was sent, and the live ledger and its cap were not changed.

**Frozen configuration** (`evaluation/live_comparison_v2.json`, frozen 2026-12-13T01:16:01Z; `./scripts/live_plan.sh check` matches):
- **Same as v1:** the scenario (sha256 `736fc157…`); model `gpt-5.4-mini-2026-03-17`; prices $0.75 / $4.50 per 1M tokens; both strategies' agent and prompt versions and prompt hashes; `tools-v3` (`1966eea2…`); result schema; retrieval index and corpus (21 chunks, `0ddf5eba…`); all limits (2 repairs, 2 transport retries, 12 tool calls, 8 rounds, 1,200 output tokens per request, 6,000 output / 80,000 input per job, 180 s).
- **New in v2:** `checks_version` `checks-v2`, and per-file SHA-256 of the code the comparison executes (20 files: `investigation/*.py`, `evaluation/diagnostics.py`, `app/cases.py`, `app/rules.py`, `streaming/cases.py`, `config/rules.json`). These come in addition to the hashes of `scenarios_v1.json`, `checks.py`, `run.py` and `live_plan.py`. Any edit to them makes `check` and the live runner refuse.
- **Budget:** cap **166,548 (proposed ceiling)**: at most 100,000 more tokens, **$0.45** at $4.50 per 1M; charged at freeze 66,548 (verified against the ledger in a read-only session); reserved 0.
- **Context, recorded but not compared:** the repeatability note, the pricing source and the git commit.
- **History:** v1 is unchanged (SHA-256 `bd5dcbe8…` before and after). v2 was frozen three times, each replacing an unused earlier freeze that no run had used: first with cap 130,000; again after the `checks.py` fix below; and finally with the 166,548 ceiling. The earlier files were kept outside the repository.

**Ledger, read in a read-only session (`default_transaction_read_only=on`) on 2026-12-13:**
- `openai-live`: 66,548 charged, 0 reserved, 6 calls, 0 unsettled.
- By basis: 27,697 reported usage, 0 conservative charges, 38,851 historical carry-over.
- Last call: 2026-12-01 00:13:49 UTC. The current budget setting is still 85,000 (remaining 18,452).

**Pricing, verified 2026-12-12 without an inference call:** OpenAI API pricing, Standard tier, `gpt-5.4-mini`: $0.75 input, $0.075 cached input and $4.50 output per 1M tokens (<https://developers.openai.com/api/docs/pricing>). The model page lists `gpt-5.4-mini-2026-03-17` as the default snapshot with the same prices and no long-context surcharge (<https://developers.openai.com/api/docs/models/gpt-5.4-mini>). Regional data-residency endpoints cost 10% more; the provider uses the default endpoint (no base URL is configured).

**Reservations, from the offline planner** (fake provider accounted as if live against isolated test ledgers; `artifacts/evaluation/live-plan-20261213T011619Z/plan.md`, `plan --margin 0.15 --max-additional-usd 0.45`):

| Path | Requests | Reservations (held only while a request is in flight) | Estimated charges |
|---|---|---|---|
| Baseline, clean | 1 | 22,066 | 5,046 |
| Baseline, 2 repairs (as observed on 2026-12-01) | 3 | 22,066 / 28,122 / 34,178 | 5,046 / 6,417 / 7,788 |
| Baseline, 1 timeout then retry | 2 | 22,066 / 22,066 | 22,066 (full reservation) / 5,046 |
| ReAct, clean | 5 | 10,101 / 12,789 / 16,462 / 20,933 / 23,984 | 1,856 / 2,463 / 3,294 / 4,307 / 4,996 |
| ReAct, 2 repairs | 7 | … / 30,041 / 36,097 | … / 6,367 / 7,738 |
| ReAct, timeout on the last request, then retry | 6 | … / 23,984 / 23,984 | … / 23,984 (full) / 4,996 |

**Pair, cumulative from 66,548 charged.** Peak need = tokens charged so far + the reservation being requested.

| Pair | Largest reservation | Estimated tokens charged | Cap needed (peak need) | At cap 166,548 | At 130,000 (for comparison) |
|---|---|---|---|---|---|
| Clean | 23,984 | 21,962 | 107,498 | fits | fits |
| Baseline 2 repairs + ReAct clean | 34,178 | 36,167 | 121,703 | fits | fits |
| Baseline timeout + ReAct clean | 23,984 | 44,028 | 129,564 | fits | fits (436 to spare) |
| Baseline clean + ReAct 2 repairs | 36,097 | 36,067 | 130,974 | fits | ReAct request 7 refused |
| Baseline clean + ReAct timeout | 23,984 | 45,946 | 131,482 | fits | ReAct request 6 refused |
| Baseline 2 repairs + ReAct 2 repairs | 36,097 | 50,272 | 145,179 | fits | ReAct request 6 refused |
| Baseline 2 repairs + ReAct timeout | 34,178 | 60,151 | 145,687 | fits | ReAct request 6 refused |
| Baseline timeout + ReAct 2 repairs | 36,097 | 58,133 | 153,040 | fits | ReAct request 6 refused |
| Baseline timeout + ReAct timeout (worst estimated) | 23,984 | 68,012 | 153,548 | fits (13,000 to spare) | ReAct request 6 refused |
| Clean, every call ambiguous (each charged its full reservation) | 23,984 | — | 172,883 | ReAct request 5 refused | ReAct request 4 refused |
| Baseline 2 repairs, every call ambiguous | 34,178 | — | 235,183 | ReAct request 2 refused | baseline request 3 refused |

The largest individual reservation on any path is 36,097. A refused request is never sent. Its run ends `LIVE_TOKEN_BUDGET_EXHAUSTED`, and the pair is reported as not comparable.

**Calibration against the 2026-12-01 live run** (same prompts, tools and limits):
- **Reservations:** live ReAct reservations were within 0.6% of the planner's (10,101 / 12,838 / 16,557 against 10,101 / 12,789 / 16,462). Live baseline repair reservations were lower (26,351 / 31,146 against 28,122 / 34,178). The refused v1 request reserved 21,078; the planner gives 20,933.
- **Charges:** live baseline charges were up to 17% above the planner's estimate (5,901 / 6,840 / 8,187 against 5,046 / 6,417 / 7,788), because real input tokens exceed the characters÷4 estimate. Live ReAct tool-call charges were lower.
- Peak need is dominated by reservations, which the planner tracks closely.

**Proposed ceiling: 166,548**, chosen for this checkpoint.
- **Spend bound:** at most 166,548 − 66,548 = 100,000 more tokens. Even if every token were billed at the output price, that is 100,000 × $4.50 / 1,000,000 = **$0.45**, exactly the limit. The planner's check passes (`within`).
- **Coverage:** all nine estimated paths fit, including timeouts and repairs in both strategies. The worst needs 153,548, leaving 13,000 tokens to spare.
- **Not covered:** the case where every call ends ambiguously and is charged its full reservation (172,883 for the clean pair). There, a request is refused before it is sent, and the pair is reported as not comparable.
- **Smallest cap with the planner's 15% margin:** 130,000 ($0.2855). It covers only the clean and two-baseline-repair pairs. A single ReAct timeout or a second ReAct repair would be refused, so it was not chosen for this checkpoint.

**Offline comparison** (fake provider, `./scripts/run_evaluation.sh --layers comparison --scenarios susp-new-category-high-amount`, report `artifacts/evaluation/20261213T010529Z-fake/`):
- **Result:** both strategies completed; the pair is comparable; 22 evidence items shared; 0 checks failed (`checks-v2`).
- **Labelling:** tokens are labelled as estimates in the report (characters / 4) and in the diagnostics.
- **Exports:** 2 diagnostics files and 2 snapshots exported, 0 export failures. After cleanup, `risklens_test` has 0 jobs and 0 provider calls for those runs, while the files remain.
- **Budget-stopped pair, end to end offline:** 23,000-token test ledgers; the baseline completed and ReAct was refused (`LIVE_TOKEN_BUDGET_EXHAUSTED`). The pair is marked not comparable (`stopped_by_live_budget_or_ledger`), and both runs' diagnostics were kept after cleanup.

**Bug found and fixed:** `evaluation/checks.py` returned no `checks_version` for runs without an answer, such as budget-stopped, failed or provider-error runs. In the comparison layer, that turned a budget-stopped pair into a `harness_error` and dropped the stopped run's details from the report. The pair was still marked not comparable, and diagnostics were exported before the checks ran. Check results are unchanged, so the version stays `checks-v2`.

**Planner changes** (`evaluation/live_plan.py`):
- per-file code pinning and `checks_version`;
- a read-only ledger session at freeze;
- per-path "cap needed" and largest reservation, with the refused request named by strategy and request number;
- a cap recommendation with an explicit margin and the spend limit;
- the reserved-versus-charged note;
- informational `context` in the manifest.

The runner's fail-closed checks are unchanged.

**The runner loads and enforces v2** (tests in `tests/test_evaluation.py`):
- `latest_manifest()` is `live_comparison_v2.json`.
- `verify_live_run`, the gate the live runner passes before it creates any provider, accepts only the exact frozen configuration. The test ledger used is in `risklens_test`, brought to 66,548 charged and 0 reserved.
- It refuses caps of 85,000 and 130,000 (`budget cap … != frozen 166548`) and a ledger that differs from the frozen state.
- The command the `live-evaluation` service runs (`--provider openai --layers comparison`), with every opt-in set but the current 85,000 budget, loads v2 by default and refuses with "nothing was sent". No provider object is created. The test used a dummy key and an unreachable base URL.

**Tests** (fake provider, `risklens_test`, paid tests disabled; the full suite also used Kafka and Redis database 15):
- `ruff check .`: clean.
- `tests/test_evaluation.py` and `tests/test_tracing.py`: 36 passed. New tests cover: refused-request detail, cap recommendation, code-hash detection, v2 manifest contents and the $0.45 bound, the end-to-end budget-stopped pair, v2 loading and enforcement, and the CLI refusal.
- **Full backend suite: 288 passed, 1 skipped** (the paid live test) in 516.8 s. It ran under an outer `timeout 1500` and `faulthandler_timeout=300`; no stack dumps were triggered.
- One earlier run of the evaluation files failed with `OSError: Cannot allocate memory` while another project's container used 4.1 GiB of the 7.7 GiB Docker VM; the rerun passed.
- Secret scan of the diff and the v2 manifest: no matches. `scripts/check_staged.py` passed on the staged files.

**Not done, pending separate approval:** the paid run itself, and changing `INVESTIGATION_LIVE_TOKEN_BUDGET` from 85,000 to 166,548. Until both happen, the runner refuses (`budget cap 85000 != frozen 166548`; tested). Commands: docs/OPERATIONS.md, "Live strategy comparison".

## Live comparison run (2026-12-01 00:13 UTC): one pair, not comparable

Exactly one authorized execution of the frozen comparison (`docker compose --profile live-test build live-evaluation`, then `run --rm live-evaluation`). The image was checked to contain the frozen versions, prompt hashes and evaluation-code hashes, and the runner's own manifest check passed (ledger before: 38,851 charged, 0 reserved). No rerun. Reports (git-ignored): `artifacts/live-runs/2026-12-01-live-comparison/` (report, both snapshots, the manifest, the pre-run plan and an export of the ledger calls), also in `artifacts/evaluation/20261201T001330Z-openai/`.

**Result: the pair is not comparable.** The baseline completed; ReAct was stopped by the live budget before its 4th request (`LIVE_TOKEN_BUDGET_EXHAUSTED`: 66,548 charged + 21,078 requested > 85,000). Both results are kept; no quality comparison is drawn and no winner is claimed. This matches the pre-run plan's "baseline with two repairs" path, which predicted ReAct would stop at its 4th request.

| | Baseline (`fixed-evidence-baseline-v1`) | ReAct (`react-agent-v3`) |
|---|---|---|
| Final status | **completed** / OK (outcome `complete`) | **failed** / `LIVE_TOKEN_BUDGET_EXHAUSTED` (stopped by budget, not by the model) |
| Tools called | 4 fixed: transaction evidence, 30-day history, pattern indicators, guidance | 3 chosen by the model: transaction evidence, account history (30-day window), pattern indicators; no guidance |
| Evidence retrieved | 22 items: decision, request, model assessment, decision features, case status, history window + 7 rows, 6 indicators, 3 playbook chunks (card testing ×2, high-value review) | 19 items: the same minus the playbook chunks |
| Initial requests / repairs / transport retries | 1 / **2** / 0 (3 requests) | 3 / 0 / 0 (3 requests; a 4th was refused before sending) |
| Tokens (provider-reported) | 17,955 input + 2,973 output; 0 reasoning; charged 20,928 | 6,638 input + 131 output; 0 reasoning; charged 6,769 |
| Reserved (sum of upper bounds) | 79,563 | 39,496 (+ the refused 21,078) |
| Estimated cost ($0.75 / $4.50 per 1M) | $0.0268 | $0.0056 |
| Elapsed (agent) | 16.1 s (provider latency 7.7 s + 4.0 s + 4.1 s) | 3.4 s (0.9 s + 1.0 s + 1.3 s) |
| Unsupported claims (automated check) | none | no answer |
| Incorrect amounts | none (5 money mentions, all equal to evidence `amount_major` values) | no answer |
| Missing required evidence | none (decision, request, history all retrieved) | none at the point it stopped; no answer was produced |
| Failed automated checks (checks-v1, as recorded) | `missing_information_names_unstored_data` (the answer's missing information does not mention device, login or location data; see the re-evaluation below: that information was not in the model's context) | `status_acceptable`, `answer_present` (budget stop) |

Total for the run: **27,697 tokens charged** (6 settled calls, 0 unsettled), estimated **$0.032**. The live ledger now reads **66,548 charged, 0 reserved, 18,452 of 85,000 remaining**; the 38,851 historical carry-over is unchanged and the six per-call rows are preserved in `risklens_ledger`.

**Review of the baseline answer against its saved evidence** (manual, one reviewer):
- Every factual statement matches the evidence: USD 2500.00 from 250,000 minor units; the USD 1000.00 review threshold (`AMOUNT_REVIEW_THRESHOLD`); 30-day median USD 39.75 over 7 prior rows (18.50–53.20, grocery and transport only); jewellery not seen in the window; no model score (`unavailable`, `MODEL_NOT_CONFIGURED`); case open, no disposition. All 8 cited evidence IDs were returned by tools.
- Legitimate explanations are phrased as possibilities ("could be a planned large purchase"); no fraud verdict; uncertainty stated in limitations.
- Omissions and weak spots: missing information does not mention that device, login and location data are not stored (the account-takeover playbook, which says so, was not among the retrieved chunks); the `conflicting_evidence` entry ("no model score was available") is an absence of evidence rather than conflicting evidence.
- Two submissions were rejected before the accepted one. **Neither rejection reason was retained.** The first used exactly the 1,200-token output cap and the second 839 tokens; the token count alone does not establish why either was rejected, and provider finish reasons were not recorded at the time.

**Gaps found in the run harness** (both fixed afterwards for future runs; see "Phase 6 reporting and evidence preservation"; nothing was reconstructed for this run):
- The snapshots keep evidence, result, usage and ledger calls but **not the job's action list** (per-round tool arguments, rejection reasons, rejected submissions). The harness deletes the evaluation jobs and checkpoints at the end, so the baseline's two rejection reasons and ReAct's exact tool arguments (beyond the 30-day window visible in the evidence ID) cannot be recovered.
- The live report reuses offline wording ("token counts from the fake provider are estimates", "verify the comparison machinery"); the tokens above are provider-reported.

**What this does and does not show.** The elapsed times and token counts above are not comparable: ReAct stopped after 3 of its requests, so no relative quality, cost or speed is claimed. One synthetic scenario, one execution, one model. It shows the frozen run, manifest checks, budget enforcement, outcome classification and snapshot preservation working with a real provider, and one baseline answer whose facts match its evidence. It does not show which strategy is better: ReAct produced no answer because the budget ran out, and the remaining 18,452 tokens are below one ReAct investigation's measured peak need (about 32,000), so no further live run fits the current cap.

## Live comparison prepared, not run (2026-11-30)

No provider call was made; the cap (85,000) and the historical charge (38,851) are unchanged.

**Frozen configuration** (`evaluation/live_comparison_v1.json`, written by `./scripts/live_plan.sh freeze`; `check` reports it matches the current code): scenario `susp-new-category-high-amount` (sha256 `736fc157…`, investigation request); model `gpt-5.4-mini-2026-03-17`; prices $0.75 / $4.50 per 1M input / output tokens (from `.env.openai`, read without the key); order baseline then ReAct; baseline `fixed-evidence-baseline-v1` / `baseline-prompt-v1` (prompt sha256 `3772d51b…`); ReAct `react-agent-v3` / `investigation-prompt-v3` (`98ead80e…`); `tools-v3` (`1966eea2…`); result schema `investigation-result-v2`; index `hash:feature-hash-v1:384:headings-v1`, 6 playbooks at version 1, 21 chunks (`0ddf5eba…`); limits: 8 rounds (questions 5), 2 repairs, 2 transport retries, 12 tool calls, 1,200 output tokens per request, 6,000 output / 80,000 input per job, 180 s, 30 s provider timeout, 8,000-character tool results; hashes of `scenarios_v1.json`, `checks.py`, `run.py`, `live_plan.py`; cap 85,000, charged at freeze 38,851 (verified read-only against the live ledger), reserved 0. The live runner refuses before creating a provider unless all of this, the layer (`comparison` only) and the ledger state still match.

**Calls, repairs and retries** (documented in docs/OPERATIONS.md): baseline 1 initial request, at most 3 rounds (1 + 2 repairs); ReAct 1 request per round, at most 8 rounds including repairs; both up to 2 transport retries per request for transient errors only; at most 9 (baseline) and 24 (ReAct) attempts, each separately reserved. Timeouts and unavailable responses are charged the full reservation.

**Cumulative plan** (`./scripts/live_plan.sh plan`, `artifacts/evaluation/live-plan-20261201T000404Z/`; the frozen scenario replayed offline with the fake provider accounted as live on isolated test ledgers; estimated live charge per answered request = estimated input + the full 1,200-token output cap):

| Strategy, path | Requests | Reservations | Estimated charges |
|---|---|---|---|
| Baseline, nominal | 1 | 22,066 | 5,046 |
| Baseline, 2 repairs | 3 | 22,066 / 28,122 / 34,178 | 19,251 |
| Baseline, 1 timeout | 2 | 22,066 / 22,066 | 27,112 (timeout charged in full) |
| ReAct, nominal | 5 | 10,101 / 12,789 / 16,462 / 20,933 / 23,984 | 16,916 |
| ReAct, 2 repairs | 7 | … / 30,041 / 36,097 | 31,021 |
| ReAct, 1 timeout | 6 | … / 23,984 / 23,984 | 40,900 |

Combined, baseline first, from 38,851 charged:
- **Both nominal:** about **21,962** additional tokens (14,762 input + 7,200 output estimated), peak need 79,801 ≤ 85,000, 24,187 left; estimated cost about **$0.044**. The only combination in which both runs finish.
- **Any repair or timeout in either strategy:** ReAct is stopped by the budget before a later request (`LIVE_TOKEN_BUDGET_EXHAUSTED`, nothing sent for it); the pair is then **not comparable** and the report says so. Phase 4's second live run needed a repair after a truncated output, so this risk is real.
- **Hard ceiling:** 46,149 additional tokens; the worst simulated case (every request charged its full reservation) stops at 44,956. **Maximum additional cost: 46,149 × $4.50 / 1M = $0.2077** (every remaining token at the output price; an upper bound).

Reservations are lower estimates for a live model that takes more rounds or writes longer outputs.

**Report fairness.** Each run is classified (`completed`, `insufficient_evidence`, `model_output_rejected`, `execution_limit`, `provider_or_infrastructure_failure`, `stopped_by_live_budget_or_ledger`). A pair with a budget/ledger stop or a provider/infrastructure failure is listed as not comparable and excluded from the comparative metrics. Evidence snapshots, results, usage and per-run ledger calls are saved per run in `snapshots/`. Offline re-run: 13 of 13 pairs comparable, all completed, 26 snapshot files.

**Tracing privacy.** A sanitizing span processor now rebuilds every span before export with allow-listed attributes only: FastAPI's automatic HTTP spans keep the route template (`http.route`, span name), method, status, scheme and server, and lose `url.path`, query strings, client addresses, user agents and events. Verified in-process (no `url.path`, no events, UUIDs only in `job.id`/`case.id`) and on traces exported to Jaeger from separate API and worker containers (`artifacts/monitoring/` latest run: 5 traces, 5 cross-process, 0 spans with `url.path`, 0 UUID attributes outside `job.id`/`case.id`, 0 events, 0 keys/merchants/amounts).

**Verification.** Backend, local CI replica: `ruff check .` clean; **237 passed, 1 skipped** (the paid live test), 0 warnings, 274 s. New tests: outcome classes, budget-truncated pairs excluded from comparative metrics, cumulative budget simulation, live-run refusal on a manifest mismatch (wrong model, cap, layers, ledger state), tracing sanitizer (no `url.path`, no events, UUIDs only as `job.id`/`case.id`).

## Phase 6 results, continued (2026-11-30): baseline, tracing, monitoring verification

Offline only: fake and scripted providers, synthetic data, uncommitted working tree on top of `ce0c059`. No OpenAI call; the live ledger and its cap were not changed.

**1. Fixed evidence-plus-summary baseline.** `investigation_strategy=baseline` (agent `fixed-evidence-baseline-v1`, prompt `baseline-prompt-v1`; the ReAct prompts and versions are unchanged). A gather step runs a predetermined plan through the same tool code path (tenant-scoped context, read-only transactions, size cap): transaction evidence, 30-day history (limit 20), pattern indicators, guidance (query from the reason codes, or the analyst's guidance question); questions use only their intent's tools. Then the model may only call `submit_findings`: one request plus up to 2 repairs, with the same validation. Baseline jobs carry their own requested versions, so ReAct and baseline workers never run each other's jobs (tested both ways). Tests: fixed plan then exactly 1 provider call; model tool calls refused (`TOOL_NOT_ALLOWED`, nothing executed); question intents gather only their tools; same validation rejects unsupported citations.

Comparison (`./scripts/run_evaluation.sh --layers comparison`, report `artifacts/evaluation/20261130T004427Z-fake/`, 13 scenarios, both strategies on the same case and data, baseline first). **Fake provider: this verifies the comparison machinery only and says nothing about which strategy gives better real-model answers.**

| Metric (mean per run unless stated) | ReAct | Baseline |
|---|---|---|
| Completed / submitted | 13/13 | 13/13 |
| Completion rate | 1.00 | 1.00 |
| Required-evidence coverage | 1.00 | 1.00 |
| Evidence items | 16.6 | 16.6 |
| Model-directed tool calls | 3.5 | 0 |
| Fixed tool calls | 0 | 3.5 |
| Provider calls | 4.5 | 1.0 |
| Repairs (total) | 0 | 0 |
| Input / output tokens (estimates, chars/4) | 8,674 / 501 | 3,215 / 432 |
| Worker elapsed / wall time | 0.050 s / 0.080 s | 0.024 s / 0.054 s |
| Runs with failed checks | 0 | 0 |

Evidence was identical in 11 scenarios. In the 2 guidance questions both retrieved the same non-guidance evidence but different playbook chunks: the fake ReAct script queries by reason codes, the baseline by the analyst's question. Budget and access differences are listed in the report: ReAct chooses tools and arguments (up to 8 rounds for investigations, 5 for questions, 12 tool calls); the baseline cannot request more evidence (at most 3 rounds). Shared: output caps 1,200 per call / 6,000 total, input cap 80,000, tool-result cap 8,000 characters, 2 repairs, identical validation.

**2. Tracing.** Optional OpenTelemetry (`RISKLENS_TRACING=otlp|console`, off by default; `opentelemetry-sdk` and `opentelemetry-exporter-otlp-proto-http` 1.45.2 pinned to the existing API version). Spans: `http.request`, `job.create`, `job.execute`, `tool.call`, `retrieval.search`, `provider.call` (one per attempt), `validation`. The creating span's `traceparent` is stored with the job (migration 009) and the worker's `job.execute` uses it as parent. Attribute allow-list; no prompts, responses, questions, retrieval queries, evidence values, credentials or merchant IDs; exceptions are not recorded; failures carry a reason code. FastAPI 0.165 also emits its own request spans (with `url.path`, which contains case and job UUIDs; no query strings or bodies).
- In-process test (`tests/test_tracing.py`, in-memory exporter): one fake investigation is one trace from the API request through `job.create` into `job.execute`, `tool.call` (all four tools), `retrieval.search`, `provider.call` and `validation`; a timeout failure marks `job.execute` with `PROVIDER_TIMEOUT_RETRIES_EXHAUSTED` and each of the 3 `provider.call` spans with `PROVIDER_TIMEOUT`, with no exception events and no provider error text; no attribute contains merchants, keys, amounts, accounts, categories or prompt text; with tracing off no trace context is stored.
- Cross-process check (`./scripts/monitoring_check.sh`, report `artifacts/monitoring/20261130T002943Z/`, separate API and worker containers exporting OTLP to Jaeger 2.23.0, queried through its v3 API): 5 worker traces, all 5 contain spans of both services; 4 completed (18 spans each for investigations: request, job.create, job.execute, tool.call, retrieval.search, provider.call, validation) and 1 `PROVIDER_DISABLED` failure as one connected trace with `job.execute` in error carrying only the code; 0 attribute values equal to keys or merchant IDs, 0 amount-like values.

**3. Retrieval report.** The report now states the calculation (a hit at k = one of the first k chunks belongs to a listed relevant document; recall@k = hits / queries with relevant documents; MRR@5 over the same queries), lists all 19 held-out queries with relevant documents, the documents of their top three chunks and the rank, reports the 5 no-relevant-guidance queries in a separate table (top document and score), and keeps the development set separate. Held-out `retrieval-eval-v1`: recall@1 0.63 (12/19), recall@3 0.68 (13/19), MRR@5 0.69, unchanged; development set recall@3 1.00, MRR 0.95. The held-out set was not used for tuning; no hybrid retrieval or reranking was added.

**4. Monitoring verification.**
- *Real Kafka (isolated topic and consumer group per test, in the disposable CI replica).* Consumer lag after consuming 1 of 6 published messages: exactly **5**; after draining with a restarted consumer: **0**. Publishing to a missing topic (auto-creation off, 3 s delivery timeout): 3 failures counted, rows kept with `publish_attempts = 1` and the error, then published on retry to the real topic and counted. This found and fixed **two metric bugs**: the consumer label allow-list used `case-consumer`/`feature-worker` while the code names are `case_consumer`/`feature_worker` (every consumer series would have been labelled `other`; a test now ties the labels to the code), and a restarted consumer's lag counted from the low watermark instead of the group's committed offset (lag overstated until messages arrived; now position, then committed offset, then low watermark).
- *Live-ledger gauges, read-only.* A `LedgerCollector` over the durable `risklens_ledger` served through a real Prometheus endpoint: `charged_tokens{basis="historical_carryover"} 38851`, `reported_usage 0`, `conservative_charges 0`, `reserved 0`, `limit 85000`, `remaining 46149`, `unsettled_calls 0`, `up 1`. Ledger account (incl. `updated_at`), calls (0) and adjustments (1 / 38,851) were byte-identical before and after; no provider was created; the legacy row still reads 0 / 38,851 / 07:40 UTC.
- *Shutdown instructions, verified on the running dev services.* With metrics on for API and worker, the previous instruction (recreate only the API) left the worker serving `/metrics` with `METRICS_PORT=9100`. Corrected instructions recreate every service started with `METRICS_PORT` (API, worker, and streaming services if used); after them both listeners were off. README and OPERATIONS updated.

**5. Ledger protections.** Offline, in an isolated test ledger with the same history (38,851 charged, cap 85,000): reserving 10,000 left 36,149; settling with reported usage 1,500 released the unused 8,500 (reserved 0, charged 40,351, remaining 44,649); a `rate_limited` call charged 0 and released its reservation; a reservation 1 token over the remaining budget was refused; directly lowering `charged_tokens` was refused by the trigger. The real ledger was not touched by tests.

**Proposed live comparison (superseded by the frozen plan in "Live comparison prepared, not run" above).** One scenario (`susp-new-category-high-amount`), baseline then ReAct, OpenAI provider, existing cumulative cap 85,000 (46,149 remaining), no budget increase:

```sh
docker compose --profile live-test build live-evaluation
docker compose --profile live-test run --rm live-evaluation --layers comparison --max-live-scenarios 1 --scenarios susp-new-category-high-amount
```

| | Baseline | ReAct |
|---|---|---|
| Provider requests | 1 (+ up to 2 repairs) | 5–6 (Phase 4 live runs: 6 and 5 rounds) |
| Largest single reservation | ≤ 23,200 (dry run, max over 13 scenarios) | 25,118 dry run; 25,115 measured live (Phase 4 run 1) |
| Peak need (charged so far + next reservation) | 23,200 dry-run max (18,909 mean) | 32,831 dry-run max (26,160 mean); 32,216 measured live (Phase 4 run 2) |
| Expected charge (reported usage) | about 4,000–6,000 (one request; the reservation is a byte-based upper bound, about 4× tokens) | about 16,000–26,000 (Phase 4 live: 22,384 and 16,467) |

Sequenced baseline first: the baseline needs at most 23,200 reserved and should charge about 5,000, leaving about 41,000 for ReAct, whose peak need was about 32,000–33,000 (live run 2 and the dry run). **It fits, with little margin**; if a ReAct reservation would exceed the remaining budget, that request is refused before it is sent (`LIVE_TOKEN_BUDGET_EXHAUSTED`) and the comparison is incomplete for ReAct. Expected total charge about 21,000–32,000; the hard ceiling is the remaining 46,149 tokens. Dry-run reservations are lower estimates (live outputs are longer than the fake script's). A comparison over several scenarios (for example 3 × both strategies, roughly 90,000+ charged) would require a budget increase decision; none is proposed here. One live pair is an anecdote, not a quality measurement.

**Verification.** Backend, local CI replica (fresh pgvector PostgreSQL, Kafka, Redis): `ruff check .` clean; **233 passed, 1 skipped** (the intentionally disabled paid live test), 0 warnings, 270 s. Frontend unchanged since the previous run (35 tests passed). Dashboard browser journeys: 3 passed; an earlier attempt run concurrently with the full backend suite on the shared Docker VM failed the main journey on a 2.8-minute `toContainText` wait and passed in 4.9 s when rerun alone (load is the likely cause; not proven). Focused: investigation 62 (incl. baseline, settlement) + 1 skipped live test, evaluation 17, tracing 3, metrics 8, streaming metric tests with real Kafka 3. Development database checksums identical before and after migration 009, the image rebuilds and the metrics on/off verification; API rules-only with PostgreSQL features, no shadow, metrics and tracing off; worker `fake`.

**Remaining Phase 6 gaps.** No live-model evaluation or live comparison has been run (prepared and disabled by default; needs authorization). Evaluation checks are deterministic proxies by one author; no LLM judge or independent annotation. Hybrid retrieval and reranking not added (the held-out result suggests paraphrase weakness; not measured against an alternative). No long load tests. Traces use in-memory Jaeger storage only. The earlier unexplained streaming timing failures remain unexplained.

## Phase 6 results (2026-11-29, in progress)

All runs used the uncommitted working tree on top of `ce0c059`, the fake or scripted providers only, and synthetic data. No OpenAI call was made.

**1. Live-call accounting isolated.**
- *Problem.* The Phase 4 live tests charged a singleton row in `risklens_test`, the same database whose test fixtures delete jobs and provider calls, and the budget tests zeroed that row temporarily. The per-call rows of both live runs were deleted that way; only the aggregate (38,851) survived.
- *Change.* A separate ledger database `risklens_ledger` (`LIVE_LEDGER_DATABASE_URL`, schema in `migrations_ledger/`) with per-call reservations and charges, explicit adjustments, and triggers that refuse deleting, truncating or decreasing a live ledger. A live worker refuses to start without it; an unreachable ledger fails the job with `LIVE_LEDGER_UNAVAILABLE` before any request. Migration 008 freezes the legacy `live_token_budget` row in every database. Offline tests use separate `test` ledgers and never touch the legacy row.
- *History preserved.* `risklens_test.live_token_budget` still reads 0 reserved / 38,851 charged, last updated 2026-11-29 07:40 UTC, and is now frozen. Both reports in `artifacts/live-runs/` are unchanged. The `openai-live` ledger records that spending as one `historical_carryover` adjustment (source `risklens_test.live_token_budget`, note that per-call rows were not retained); a second carry-over attempt was refused as already recorded. No per-call records were created for it.
- *Budget relation.* `INVESTIGATION_LIVE_TOKEN_BUDGET` is cumulative over the ledger's whole history. With the last authorized 85,000: 38,851 charged, 0 reserved, **46,149 remaining** (`budget status`, verified). Nothing was replenished.
- *Tests* (`tests/test_investigation.py`, offline): upper-bound reservation and settlement; refusal before exceeding; ambiguous vs definitive charges; concurrent reservations (8 threads, exactly 3 of 300 fit 1,000); unsettled reservations survive a restart and are charged by `settle-stale`; job cleanup leaves the ledger intact; test ledgers isolated from each other; live-ledger rows cannot be reset, deleted, re-purposed or truncated; legacy row frozen; a live ledger in the job database is refused; a live worker without a ledger refuses to start; an unreachable ledger fails closed with 0 provider calls; carry-over is explicit, once only and read-only on its source.

**2. Evaluation set and runner** (`evaluation/`, docs/EVALUATION.md). 13 synthetic scenarios across 8 categories and 24 retrieval queries (6 paraphrase groups plus 5 with no relevant guidance), written separately from the development examples (a test checks no query repeats a development query). Labels and patterns are by one author; not independent annotation.

**3. Results** (`./scripts/run_evaluation.sh`, report `artifacts/evaluation/20261129T232953Z-fake/`, fake provider):

| Layer | Result | What it shows |
|---|---|---|
| Workflow, scenarios | 13/13 submitted completed; every check passed (required tools 13/13, required evidence 13/13, indicator states 7/7, late rows 1/1, guidance 1/1, case unchanged under injection 2/2); completion rate 1.00 | The pipeline gathers the expected evidence and handles the scenario data correctly. **Fake provider: workflow only.** |
| Workflow, failure injection | 8/8 as expected: timeouts → `PROVIDER_TIMEOUT_RETRIES_EXHAUSTED`; malformed output → `MALFORMED_MODEL_OUTPUT`; invalid final JSON → `INVALID_FINAL_OUTPUT`; unsupported citation → `INVALID_EVIDENCE_REFERENCES`; budget exhausted and ledger unavailable → failed with 0 provider calls; tenant isolation (404); incompatible worker leaves the job queued with 0 attempts | Failure handling, budget enforcement and isolation |
| Answers (deterministic proxies) | all checks passed (citations 13/13, money 13/13, exact JPY/KWD amounts 2/2, no unsupported claims 13/13, ...) | Only that the fake script's output satisfies the checks. **Not LLM quality.** Unit tests show each check fails on bad answers (fraud assertions, misread minor units, unknown citations, missing sections) |
| Retrieval, held-out | recall@1 0.63, recall@3 0.68, MRR@5 0.69 over 19 queries; by group hit@3: case handling 4/4, takeover 3/3, legitimate 3/3, velocity 2/3, high value 1/3, **model scores 0/3** | The lexical hashed-vector retriever handles shared wording but misses paraphrases |
| Retrieval, development set (not held-out) | recall@3 1.00, MRR 0.95 | The Phase 4 sanity check overstated retrieval quality |
| No-relevant queries | top scores 0.08–0.18 vs relevant hits ≥ 0.16 (median 0.25) | No score threshold cleanly separates them; the retriever always returns k chunks |

Scenario runs took 2.8 s for 13 (mean 0.14 s wall each, fake provider, in-process): a harness timing, not a performance measurement.

**4. Monitoring** (`observability/metrics.py`, `monitoring/`, compose profile `monitoring`). Metrics listeners start only with `METRICS_PORT`; default startup is unchanged (`db`, `api`, no listener). Prometheus v3.16.0 and Grafana 13.3.2 bind to localhost; Grafana is read-only (anonymous viewer, no login). The provisioned dashboard has 28 panels.

Controlled check (`./scripts/monitoring_check.sh`, report `artifacts/monitoring/20261129T232723Z/`, isolated containers against `risklens_test`, fake provider, about 2 minutes):
- Known traffic was reflected exactly: 24 new decisions (16 allow, 4 review, 4 block, all `unavailable/MODEL_NOT_CONFIGURED`), HTTP 401 ×3, 404 ×2, 422 ×2 by route template, 24 pending `transaction.decided` outbox events (no publisher), 4 fake jobs completed (`provider_class="fake"`), the deliberately version-mismatched job refused once and reported as 1 waiting mismatch, 18 fake provider calls with tokens labelled `estimated` (33,647 in / 2,153 out) in both worker counters and database gauges, live tokens 0, no live-ledger series (no live worker).
- Labels: 254 series, 39 metric names, 51 distinct label values; 0 UUID-like values, 0 keys or merchant IDs.
- Means for this short run (not benchmarks): HTTP 6–36 ms by route, fake job execution 0.23 s, queue wait 0.21 s (investigations) / 0.36 s (question). Rate-based p95 panels were NaN or sparse after a two-minute run.
- Tests (`tests/test_metrics.py`): route templates and no IDs in labels after real API traffic; replays not counted as decisions; database gauges for backlog and waiting mismatches; fake tokens never reported as live; ledger gauges by basis and when unreachable; consumer-lag arithmetic. The real-Kafka publisher test asserts the publication counter.
- Not exercised in the controlled check: consumer lag and publication failures with a real Kafka (lag is unit-tested; the publication counter is checked in the streaming integration test), and live-ledger gauges with a live worker.

**Verification.** Frontend: typecheck, lint, 35 tests, build passed. Backend focused suites passed (investigation 55 + 1 skipped live test, evaluation 16, metrics 7, dashboard and API). Full backend suite in the local CI replica (fresh pgvector PostgreSQL, Kafka, Redis): `ruff check .` clean; **220 passed, 1 skipped** (the intentionally disabled paid live test), 0 warnings, 253 s. GitHub Actions has not run it. Dashboard browser journeys (`scripts/dashboard_e2e.sh`): 3 passed. Development database checksums (24,295 transactions, 452 cases, 5 jobs, 24,312 audit records, ledger row 0/0) identical before and after migration 008, the image rebuilds and the API/worker recreation; the API is still rules-only with PostgreSQL features and no shadow, metrics off; the worker is still `fake`.

**Phase 6 gaps.** Not done: the fixed evidence-plus-summary baseline vs ReAct comparison; tracing; any live-model evaluation (the runner is ready and disabled by default); hybrid retrieval or reranking (the held-out result suggests it may help; not justified by a measured comparison yet); long load tests (deliberately not run on the shared Docker VM). Evaluation checks are deterministic proxies by one author; no LLM judge or independent annotation.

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
- *Risk.* The budget tests' `budget_row` fixture zeroes the singleton `risklens_test` ledger for each test and restores it afterwards. Focused Phase 5 runs included those tests against `risklens_test`, and the ledger still reads 38,851. A test process killed mid-test could leave it at zero, however. Full-suite runs in this phase used the disposable CI replica, not `risklens_test`. Not changed in Phase 5. *Resolved in Phase 6:* the fixture was removed, tests use separate test ledgers, and the row is frozen by migration 008 (see Phase 6 results).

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

Review the live comparison result (one pair, not comparable: ReAct was stopped by the budget). 18,452 of the 85,000 cumulative tokens remain, which is below one ReAct investigation's measured peak need, so no further live run fits without a budget decision by you. Diagnostics preservation and report wording are fixed; any future live run needs a new freeze (`live_comparison_v2`) and plan, and a budget decision by you. Then decide on analyst authentication and roles before any shared use.

Earlier note (Phase 5):

Review Phase 5 (dashboard and docs), then decide on analyst authentication and roles before any shared use. Any further live investigation still needs your explicit authorization and a rebuild of the `live-investigation-test` image.

Earlier note (Phase 4):

Review the outcome-semantics fix. Any further live run needs your explicit authorization (46,149 of the 85,000-token budget remain) and a rebuild of the `live-investigation-test` image first, so it contains the v3 code. Phase 5 has not started.

# Operations and troubleshooting

## Docker cannot connect

Start Docker Desktop and wait until its engine is ready. Run `docker version` and `docker compose version`. The supplied Docker image targets Python 3.12 and supports the normal arm64/amd64 base-image workflow.

## API is unhealthy

Run `docker compose logs --tail=100 api` and `docker compose logs --tail=100 db`. Confirm the migration command completed. Run `docker compose run --rm api python -m app.database` if the schema is missing.

## API database connection pool

The API borrows PostgreSQL connections from a pool. Two settings control it (`.env` or the API container's environment). The API reads them when it starts, so recreate the API after changing them.

| Setting | Default | Allowed | Meaning |
| --- | --- | --- | --- |
| `DB_POOL_MAX_SIZE` | `5` | 1–100 | Most connections one API process holds at once. The pool keeps at least 1 open and grows up to this number. |
| `DB_POOL_TIMEOUT_SECONDS` | `2.0` | more than 0, up to 60 | How long a request waits for a free connection before the API answers **503** ("Database unavailable; retry safely with the same idempotency key"). |

- **The maximum applies per API process.** Each process (each API container, or each worker if you run uvicorn with `--workers N`) has its own pool. The Compose API runs one process. Worst case for the API: `API processes × DB_POOL_MAX_SIZE`. For example, 3 containers with 2 workers each and `DB_POOL_MAX_SIZE=5` can hold 30 connections.
- **Other services open their own connections** and must fit too: the investigation worker, the outbox publisher, the streaming consumers, migrations, `python -m app.analysts`, and the API's metrics collector (only when `METRICS_PORT` is set; it does not use the pool). Keep the total below PostgreSQL's `max_connections` (100 in the Compose database), leaving room for administration.
- **Invalid values stop startup.** A value outside the range, or one that is not a number, makes the API exit with a validation error that names the setting, for example `db_pool_max_size: Input should be greater than or equal to 1`.
- **503s with a healthy database** mean every connection was busy for the whole timeout. Raise `DB_POOL_MAX_SIZE` only if the database has connections to spare; otherwise add capacity or reduce load. A longer timeout trades 503s for slower responses.
- **After a PostgreSQL restart,** a request can still get one 503 for each stale pooled connection. The pool discards the connection and the next request reconnects.

## API request limits (body size and per-merchant rate)

Set these in `.env` or the API container's environment. The API reads them at startup, so recreate it after a change.

| Setting | Default | Allowed | Meaning |
| --- | --- | --- | --- |
| `MAX_REQUEST_BODY_BYTES` | `65536` | 1,024 – 10,485,760 | Larger bodies get 413 on every route, before authentication or any database access. |
| `RATE_LIMIT_REQUESTS` | `1200` | 0 – 1,000,000 | Requests per merchant per window on the merchant-authenticated `/v1` routes; `0` turns the rate limit off. |
| `RATE_LIMIT_WINDOW_SECONDS` | `60` | 1 – 3,600 | Fixed window length. Over the limit: 429 with `Retry-After`. |

- **Routes:**
  - **Rate-limited:** every `/v1` route except `/v1/whoami`: transactions (submit, get, list), overview, transaction summaries, cases, evidence, history, dispositions, investigations and questions (start, list, get) and job evidence.
  - **Not rate-limited:** `/health/*`, `/auth/*` and `/v1/whoami`.
  - **Body size:** applies to every route.
  - Details and example responses: docs/API.md, "Request limits".
- **Keying:** by the authenticated merchant (the API key's merchant, or the merchant an analyst acts for). One merchant's limit never affects another merchant. The service key and the signed-in analysts of a merchant share one budget.
- **Shared across processes:** counts live in PostgreSQL (`api_rate_limits`, migration 013). Every API process, uvicorn worker and container counts against the same limit, with no extra service, so the default Compose stack is still just `db` and `api`.
  - Each limited request does one atomic insert-or-increment on the merchant's row for the current window, so concurrent requests cannot over-admit.
  - Each merchant keeps one row, because finished windows are deleted when a new window starts.
  - Windows are computed from each API host's clock, so keep hosts on NTP.
- **Fixed windows** allow up to 2 × the limit in a short burst across a window boundary. Rejected requests still count until the window ends.
- **When the counter is unavailable:** if PostgreSQL cannot be reached or the update fails, limited routes return 503 ("Database unavailable; retry safely with the same idempotency key"). That is the same as any other database failure on those routes, all of which need PostgreSQL anyway; nothing is processed unlimited. If the table is missing (migration 013 not applied), the API refuses to start while the rate limit is on.
- **Monitoring:** `risklens_http_limited_total{reason="body_too_large"|"rate_limited"}` (with `METRICS_PORT`). 413 and 429 also appear in `risklens_http_requests_total` as status class `4xx`.
- **Tools that send faster than the default:**
  - `scripts/reliability_check.sh` turns the limit off for its isolated API (`RATE_LIMIT_REQUESTS=0`), because it drives up to 80 requests/s through two merchants.
  - For a fast dataset replay (`scripts/replay_dataset.py`, sequential) against the development API, set `RATE_LIMIT_REQUESTS=0` or a higher value in `.env` and recreate the API first. Otherwise requests over 20/s on average get 429 and count as replay errors.
- **Upgrading:** apply migration 013 before starting the new API image: `docker compose run --rm api python -m app.database`.

## Database authentication fails after changing .env

The PostgreSQL volume retains its initial password. Restore the original local .env or deliberately change the database role password. Re-running setup_local.py preserves the file. Avoid deleting a volume with useful data.

## Port already in use

Change API_PORT in .env, restart the API with `docker compose up -d --wait api`, and open the new port. The in-container simulator uses port 8000 regardless of the host mapping.

## Duplicate request returns 409

Use the original payload for a retry. A changed payment needs a new external ID and idempotency key. Do not generate a new key merely to bypass a failed retry.

## Rule changes appear stale

Rebuild and recreate the API because the current image copies config files at build time. Run `docker compose build api` then `docker compose up -d --wait api`. Existing idempotent responses intentionally preserve the original stored decision.

## Local development without the API container

Run PostgreSQL separately, set DATABASE_URL to its reachable host/port, install requirements-dev.lock in a Python 3.12 virtual environment, run `python -m app.database`, then `uvicorn app.main:create_app --factory --reload`. Compose's hostname `db` resolves only inside its network.

## Model training fails

`Missing dataset files` or `Checksum mismatch`: download or re-download the files described in docs/DATA_CARD.md into `data/raw/sparkov-kartik2112-v1/`. Training refuses changed data rather than silently producing a different model. `already exists`: identical inputs produce the same model version; inspect the existing bundle or delete that folder deliberately before retraining. One recorded run took about 5 minutes with 8 threads on a 15-CPU, 8 GB Docker Desktop VM; peak memory was not measured.

## Model setting changes have no effect

The API reads MODEL_* settings when its container is created. After changing them, run `docker compose up -d --wait api`. `docker compose restart api` reuses the old environment (verified 2026-11-28). Bundles are mounted read-only from `./artifacts`, so no rebuild is needed for a new bundle. Code changes do need `docker compose build api`.

## Model scoring shows unavailable

`MODEL_NOT_CONFIGURED`: set MODEL_BUNDLE_PATH to a folder under `artifacts/models/` and recreate the API. `MODEL_LOAD_FAILED`: run `docker compose logs api | grep -i model` for the validation error (checksum, schema, feature count or threshold). Retrain or restore the bundle. Set MODEL_REQUIRED=true if the service should refuse to start without a valid model. Changing the bundle or thresholds affects new transactions only; retries keep their stored decision.

## Model promotion and rollback (Phase 7)

The scoring model is a versioned bundle under `artifacts/models/<model_version>/`. The API loads it at startup from `MODEL_BUNDLE_PATH`; with no path, decisions are rules-only (the default). The Isolation Forest stays in shadow mode (scores recorded, decisions unaffected) unless `MODEL_ANOMALY_POLICY_ENABLED=true`. Promotion keeps that mechanism: the API is recreated with the new path. `scripts/model_promote.sh` adds a validation gate before the switch, a verification after it, and a history used for rollback. Retraining, MLflow and the investigation agent are out of scope.

```sh
./scripts/model_promote.sh status                                        # 1. what the API serves now
./scripts/model_promote.sh validate artifacts/models/<candidate_version> # 2. the API's own startup checks
./scripts/model_promote.sh promote  artifacts/models/<candidate_version> # 3. validate -> recreate -> verify -> record
#    then set MODEL_BUNDLE_PATH=artifacts/models/<candidate_version> in .env (the script warns until you do)
./scripts/model_promote.sh rollback                                      # 4. back to the bundle before the last promotion
```

- **Status:** `GET /health/model` (also `curl -fsS http://127.0.0.1:8000/health/model`) reports `status` (`loaded`, or `unavailable` with `MODEL_NOT_CONFIGURED` / `MODEL_LOAD_FAILED`), `model_version`, `identity_sha256`, the thresholds in effect and `anomaly_policy` (`shadow` / `enabled`). A healthy `/health/ready` alone does not show this: an API whose bundle failed to load is ready but serves rules-only.
- **Validate** runs `python -m scripts.model_promote validate <dir>` in the API image: the same `ModelService` startup code, with `MODEL_REQUIRED=true`. It checks artifact checksums, the feature schema and names, model shapes, a probe score and the review thresholds (manifest or `MODEL_*_THRESHOLD` overrides). It prints the version and thresholds, or `INVALID candidate <dir>: <reason>` with exit 1. The candidate must be under `artifacts/`, the only directory mounted into the API.
- **Promote:**
  - A candidate that fails validation is **refused before the API is touched**. It prints `REFUSED: … The API was not touched; it still serves <version>` and exits 1, so the current model keeps scoring.
  - A valid candidate is deployed with `MODEL_BUNDLE_PATH=<dir> docker compose up -d --wait api`, then the script checks that `/health/model` reports the candidate's version.
  - If it does not, the script recreates the API with the previous bundle, verifies that, and exits 1.
  - Each switch is appended to `artifacts/model-promotions.jsonl` (`PROMOTION_LOG`): time, operator, from/to path and version.
- **Rollback:** reverses the most recent promotion still in effect: the bundle that served before it, or rules-only if there was none. The previous bundle is validated again before switching. Repeated rollbacks walk back further.
- **Downtime:** recreating the API container interrupts it. The drill measured 2.5–2.8 s of failed readiness polls per switch, and 9–10 s per command. Clients should retry with the same `Idempotency-Key`; a retry is never re-scored. A refused candidate causes no outage.
- **What never changes:** stored decisions keep the model version, scores and thresholds they were made with. A promotion or rollback affects new transactions only, and idempotent retries return the stored decision.
- **Persisting the choice:** `MODEL_BUNDLE_PATH=<dir> docker compose up` applies to that command only. Set the same value in `.env` so a later `docker compose up` (for example after a code rebuild) keeps the promoted bundle. The script never edits `.env`; it warns while `.env` differs.
- **Drill:** `./scripts/model_promotion_drill.sh` (about 75 s) runs the whole procedure against a disposable Compose project (`risklens-promo-<id>`: its own db, API, network, volume and free port) with two throwaway bundles and two invalid candidates. It removes everything afterwards (`KEEP=1` keeps it). It never touches the development stack, `artifacts/models` or the live ledger.

### Evaluating a candidate in shadow (Phase 7)

Before promoting, run the candidate beside the serving model on live traffic. Shadow mode is off unless `MODEL_CANDIDATE_BUNDLE_PATH` is set.

```sh
./scripts/model_promote.sh shadow artifacts/models/<candidate_version>   # validate, recreate API, serving unchanged
./scripts/model_promote.sh status                                       # "candidate": status, version, counts, last_error
./scripts/model_promote.sh shadow-report --since 2026-12-13T00:00:00Z   # paired scores, disagreements, failures
./scripts/model_promote.sh shadow-off                                   # stop shadow scoring
```

- **What it does:** for every transaction the serving model scores, the candidate scores **the same decision-time snapshot**: the same `features` dict and `feature_as_of`. The result goes to `transactions.candidate_assessment` (migration 015):
  - `status`: `scored`, `error`, `invalid_features`, `not_scored` or `unavailable`;
  - `model_version`, `fraud_probability`, `anomaly_score` and the candidate's own `fraud_review_threshold`;
  - `features_sha256` and `latency_ms`;
  - `would_decide` (the same rules plus the candidate's threshold) and `agrees` (whether that matches the served decision).
- **What it never does:** affect the decision. The decision, the response, the audit record and the outbox event come from the rules and the serving model only, as before. Idempotent replays return the stored decision, whatever candidate is configured later. Transactions decided without a candidate have `NULL` here.
- **When no candidate score is possible:** the candidate needs a serving model's feature snapshot. If the serving model falls back (rules-only, unsupported currency or category, stale or invalid features), the record is `not_scored` with the serving fallback reason.
- **Failures are isolated and visible:**
  - **Invalid candidate:** a candidate that fails to load leaves serving unchanged, even with `MODEL_REQUIRED=true`, which applies to serving only. `/health/model` then shows `candidate.status: unavailable`, `reason: CANDIDATE_LOAD_FAILED` and the error.
  - **Failure at scoring time:** recorded as `status: error`, `reason: CANDIDATE_SCORING_ERROR`, and counted in `candidate.counts`. `candidate.last_error` keeps the message, the API logs a warning, and the metric is `risklens_candidate_scores_total{status}`.
- **Gate:** `shadow` validates the candidate first, with the same checks as promotion, and refuses an invalid one without touching the API.
- **Persistence:** a later `promote` or `rollback` recreates the API **without** a candidate, unless `MODEL_CANDIDATE_BUNDLE_PATH` is set in `.env` or the shell.
- **Inspect with SQL:**

  ```sql
  SELECT decision->'model_assessment'->>'fraud_probability' AS serving, candidate_assessment->>'fraud_probability' AS candidate,
         decision->>'decision' AS decided, candidate_assessment->>'would_decide' AS candidate_would, candidate_assessment->>'agrees'
  FROM transactions WHERE candidate_assessment IS NOT NULL ORDER BY created_at DESC LIMIT 20;
  ```

- **Overhead (drill):** candidate scoring took 0.65–0.87 ms (median) per transaction. Enabling or disabling the candidate recreates the API, about 2.6 s of unavailability.

## Many stale_features or invalid_features decisions

`FEATURE_SNAPSHOT_BEHIND_EVENT` means clients send occurred_at more than MODEL_FEATURE_MAX_LAG_SECONDS ahead of the database clock. Check client clocks. `HISTORY_LIMIT_EXCEEDED` means an account has more than MODEL_HISTORY_MAX_ROWS transactions in 30 days. `CURRENCY_NOT_IN_FEATURE_CONTRACT` means the model only covers USD. All of these fall back to the rule decision.

## Streaming (Phase 3): start, stop, inspect

```sh
docker compose run --rm api python -m app.database            # applies migration 003 if needed
docker compose --profile streaming up -d --wait kafka redis
docker compose --profile streaming up -d publisher case-consumer feature-worker
docker compose --profile streaming ps
docker compose --profile ml run --rm --no-deps trainer python -m scripts.streaming_report
docker compose --profile streaming stop publisher case-consumer feature-worker kafka redis
```

The first publisher start publishes every pending outbox row, including historical ones (20,206 in the development database, about 12 s). The first feature-worker start rebuilds Redis from PostgreSQL.

What survives what:

| Component | Storage | `stop` / `restart` | `down` | `down -v` |
|---|---|---|---|---|
| PostgreSQL (transactions, outbox, cases, ledgers) | named volume `postgres_data` | kept | kept | **deleted; never do this** |
| Kafka (topic log, consumer offsets) | container writable layer, no volume | kept | lost | lost |
| Redis feature state | memory only, no persistence by design | **lost** (rebuilt from PostgreSQL) | lost (rebuilt) | lost (rebuilt) |

Redis is a rebuildable cache, never a source of truth. While it is being rebuilt, the Redis feature source and shadow report `FEATURE_STORE_NOT_INITIALIZED`, and the serving PostgreSQL source is unaffected. After `docker compose down`, restart the services, then run `docker compose --profile streaming run --rm case-consumer python -m streaming.cases --reconcile`. Kafka offsets restart from the beginning of a new, empty topic; the outbox rows are already marked published. The feature worker rebuilds Redis automatically. Do not run `docker compose down -v`; it would also delete the PostgreSQL volume.

## Pending outbox events or consumer lag do not drain

Check `docker compose --profile streaming logs publisher case-consumer feature-worker`. Rows with `last_publish_error` show failed deliveries; they are retried with backoff. Messages that can never be processed are in `consumer_dead_letters` and do not block their partition. Offsets are committed after each message's database or Redis work. Since Phase 7 the commit is asynchronous (a synchronous commit could hang indefinitely once the group coordinator was lost); a failed commit only causes redelivery, which every consumer deduplicates by event ID, and is counted in `risklens_consumer_commit_failures_total`. (The Phase 3 figure of about 150 messages per second was measured with synchronous commits and has not been re-measured.)

After a Kafka outage (Phase 7 reliability check, Kafka paused 10 s):
- **A consumer that stays out of its group** ("Consumer group session timed out … without a successful response from the group coordinator (broker -1)", then repeated `REQTMOUT … GroupCoordinator … 1 out-queue`) is now abandoned once its group state has not been `up` for `CONSUMER_COORDINATOR_TIMEOUT_SECONDS` (default 90). The service logs the failure and recreates the consumer after 5 s; `risklens_consumer_recreated_total` counts it. Before Phase 7 such a consumer stopped consuming without an error until it was restarted, which still fixes it: `docker compose --profile streaming restart case-consumer feature-worker`.
- **Feature watermarks stop advancing with "Watermark tick skipped (… FENCED_LEADER_EPOCH …)"**: the worker now discards its admin client after a failed lookup and recovers on the next tick (`risklens_feature_watermark_tick_failures_total`). Until watermarks advance, Redis-sourced features fall back to rules (`stale_features`), never to incomplete history.

## Redis feature source reports stale or missing features

- `FEATURE_STORE_NOT_INITIALIZED`: Redis restarted; the feature worker rebuilds it. If the worker is down, start it, or run `docker compose --profile streaming run --rm feature-worker python -m streaming.features --rebuild`.
- `FEATURE_WATERMARK_MISSING` or `FEATURE_SNAPSHOT_BEHIND_EVENT`: the feature worker is down or lagging.
- `FEATURE_PIPELINE_BEHIND`: the account has committed events that are not applied yet. This is normal for back-to-back requests on one account, because the pipeline takes hundreds of milliseconds.

Never delete individual feature keys by hand: rebuild detection relies on the `initialized` marker disappearing together with the data. To return to PostgreSQL features: `FEATURE_SOURCE=postgres docker compose up -d --wait api`.

## Investigations (Phase 4)

```sh
docker compose build db && docker compose up -d --wait db             # PostgreSQL 16 + pgvector, same volume
docker compose run --rm api python -m app.database                     # migration 004
docker compose run --rm --no-deps api python -m investigation.rag ingest
INVESTIGATION_PROVIDER=fake docker compose --profile investigation up -d --build investigation-worker
docker compose --profile investigation logs --tail=50 investigation-worker
docker compose --profile investigation stop investigation-worker
```

- **Database image.** `db/Dockerfile` adds only `postgresql-16-pgvector` to the same `postgres:16-bookworm` base, so the PostgreSQL version (16.16) and glibc collations match the existing `postgres_data` volume. Before switching, back up with `docker compose exec -T db pg_dump -U risklens -d risklens -Fc > data/backups/<name>.dump` (`data/` is git-ignored).
- **Ingestion.** Repeatable: a rerun adds nothing. Changing a document's text requires a new `version` in its front matter; otherwise ingestion refuses it.
- **What retrieval uses today.** Only pgvector cosine similarity over `feature-hash-v1` vectors. These are signed hashes of the query's and chunk's words and word pairs, so retrieval is **lexical matching expressed as vectors**. No semantic embedding model and no hybrid keyword + embedding search is used. OpenAI embeddings are supported by configuration but have not been run.
- **Retrieval index.** A different `EMBEDDING_PROVIDER`, `EMBEDDING_MODEL` or `EMBEDDING_DIMENSIONS` creates a separate index; ingest again for it. Retrieval never mixes indexes.
- **Worker restart.** Jobs are leased. If a worker dies, its job is claimed again after `INVESTIGATION_LEASE_SECONDS` and resumes from its last LangGraph checkpoint. A job claimed more than `INVESTIGATION_MAX_ATTEMPTS` times fails with `ATTEMPTS_EXHAUSTED`. To retry a failed or incomplete job, start a new investigation version, or delete the job row deliberately.
- **`PROVIDER_DISABLED`.** The worker has no provider. Set `INVESTIGATION_PROVIDER=fake` (offline) or `openai`, then recreate the worker.
- **`PROVIDER_*_RETRIES_EXHAUSTED`.** The provider timed out, was rate-limited or was unavailable for every bounded retry. Transaction scoring is unaffected. Check provider status and quotas.
- **`LIVE_TOKEN_BUDGET_EXHAUSTED`.** The next request's upper bound would exceed `INVESTIGATION_LIVE_TOKEN_BUDGET` (rules below). The job result shows `limit`, `charged`, `reserved` and `requested`. Raise the budget deliberately.

### Live-call budget rules (`investigation/budget.py`)

- **Before every live request, including each retry,** the worker reserves an upper bound: UTF-8 bytes of the messages and tool definitions × 1.10, + 8 per message + 256, + `max_completion_tokens`.
  - No token is shorter than one byte, so this bound covers the input.
  - `max_completion_tokens` caps visible output **and** reasoning tokens.
- **Where the accounting lives (Phase 6).** In a separate ledger database, `risklens_ledger` (`LIVE_LEDGER_DATABASE_URL`), not in the job database. Test fixtures clean up jobs and provider calls in `risklens_test`; they never connect to the ledger database. Live-ledger rows cannot be deleted, truncated or reset, and `charged_tokens` cannot decrease (database triggers in `migrations_ledger/`). A live worker refuses to start without a ledger, and if the ledger is unreachable no paid request is made (`LIVE_LEDGER_UNAVAILABLE`). The old singleton `live_token_budget` row is frozen by migration 008.
- **Reservations are atomic.** They are taken under a row lock on the ledger account, so concurrent jobs and workers cannot spend the same budget.
- **After the request, the reservation is replaced by a charge:**

  | Outcome | Charge |
  |---|---|
  | Success with reported usage | input + output tokens (output includes reasoning) |
  | `rate_limited`, `auth`, `bad_request` | 0 (the provider refused the request) |
  | Timeouts, connection errors, 5xx, unexpected errors, success without usage | the full reservation (the request may have been processed and billed) |

- **Worker restarts.** A reservation left by a crashed worker stays counted (`ledger_calls.settled = false`). `python -m investigation.budget settle-stale` turns old ones into charges and never frees budget.
- **Budget and history.** `INVESTIGATION_LIVE_TOKEN_BUDGET` limits charged + reserved tokens over the ledger's **whole history**, including the historical carry-over. The `openai-live` ledger starts with the Phase 4 spending (38,851 tokens) recorded as one explicit `historical_carryover` adjustment, so with the last authorized cumulative budget of 85,000, 46,149 tokens remain. Raising the limit is a deliberate decision; nothing resets it.
- **Status** (charged tokens split into reported usage, conservative full-reservation charges and historical carry-over):

```sh
LEDGER='env LIVE_LEDGER_DATABASE_URL="$(python -c "import os; from psycopg.conninfo import make_conninfo; print(make_conninfo(os.environ[\"DATABASE_URL\"], dbname=\"risklens_ledger\"))")"'
docker compose run --rm --no-deps -T api sh -c "$LEDGER INVESTIGATION_LIVE_TOKEN_BUDGET=85000 python -m investigation.budget status"
```

- **Setting up the ledger** (already done on this machine; for a new installation):

```sh
docker compose exec db createdb -U risklens risklens_ledger
docker compose run --rm --no-deps -T api sh -c "$LEDGER python -m investigation.budget migrate"
# Only if an older installation charged live calls to the legacy row: preview, then record once.
docker compose run --rm --no-deps -T api sh -c "$LEDGER INVESTIGATION_LIVE_TOKEN_BUDGET=85000 python -m investigation.budget carry-over --from-dbname risklens_test"
docker compose run --rm --no-deps -T api sh -c "$LEDGER INVESTIGATION_LIVE_TOKEN_BUDGET=85000 python -m investigation.budget carry-over --from-dbname risklens_test --confirm"
```

Measured reservations for one five-request investigation (from a stored fake-provider run with the default limits): 7,594, 10,316, 18,343, 21,948 and 24,999 tokens. Actual usage is lower (the input sent was 68.8 KB of JSON). A 60,000-token budget therefore covers **about one investigation**, not several. The peak need is about 40,000 (tokens already charged plus the final reservation), and the worst case if every call ended ambiguously is 83,200, so the budget stops the run first.

**Maximum spend for a budget B** is at most B × max(input price, output price) per token, because the budget caps the tokens that can be charged. For B = 60,000 and a model priced at $1 / $5 per 1M input / output tokens, the cap is $0.30; a typical completed run would use roughly 20,000–26,000 tokens (about $0.03–0.06 at those prices). Use the actual prices of the model you choose.

### Live strategy comparison (opt-in, paid; run once on 2026-12-01, not comparable)

Runs the baseline and then the ReAct agent on one frozen synthetic case with the OpenAI provider.

**Provider calls, repairs and retries** (current limits; `investigation_*` settings):

| | Baseline | ReAct (investigation) |
|---|---|---|
| Initial requests | 1 summary request after the fixed evidence plan | 1 per round; the model picks tools round by round (6 and 5 requests in the two Phase 4 live runs; 5 in the offline replay) |
| Rounds (each round = one answered request) | at most 3 = 1 + 2 repairs | at most 8, repair rounds included (questions: 5) |
| Invalid-output repairs | at most 2 per job (`MAX_REPAIRS`): a rejected or truncated submission gets one more round with the rejection message | same, within the 8 rounds |
| Transport retries | per request, up to 2 retries (3 attempts) for transient errors only (`timeout`, `rate_limited`, `unavailable`), backoff 1 s then 2 s, never past the 180 s job limit; `auth`, `bad_request` and other errors fail at once | same |
| Most requests possible | 3 rounds x 3 attempts = 9 | 8 x 3 = 24 |
| Other caps | 1,200 output tokens per request, 6,000 output and 80,000 input tokens per job (checked before each round), 12 tool calls (ReAct) | same |

Every attempt reserves its own upper bound in the live ledger before it is sent. Charges: reported usage for answered requests, the **full reservation** for timeouts, `unavailable` and other ambiguous outcomes, 0 for `rate_limited`, `auth` and `bad_request`. A reservation that would take charged + reserved past `INVESTIGATION_LIVE_TOKEN_BUDGET` (cumulative; 38,851 already charged) is refused before anything is sent, and that run ends `LIVE_TOKEN_BUDGET_EXHAUSTED`.

**Freeze, check, plan (no provider calls):**

```sh
./scripts/live_plan.sh freeze --scenario susp-new-category-high-amount --model gpt-5.4-mini-2026-03-17 \
  --input-usd-per-mtok 0.75 --output-usd-per-mtok 4.50 --cap 85000 --charged 38851   # writes evaluation/live_comparison_v1.json
./scripts/live_plan.sh check    # current configuration vs the manifest
./scripts/live_plan.sh plan     # offline reservation plan -> artifacts/evaluation/live-plan-<timestamp>/plan.md
```

`freeze` writes the next `evaluation/live_comparison_v<N>.json` and never overwrites an earlier one (v1 is the record of the 2026-12-01 run); `check`, `plan` and the live runner use the newest. The manifest freezes the scenario (and its hash), model, prices, both strategies' agent and prompt versions and prompt hashes, tool and result schemas, retrieval index and corpus hash, the limits above, the hashes of the scenarios, checks, runner and planner, the cap and the ledger state. Any code or configuration change makes `check` fail; re-freeze and re-plan deliberately.

**Run (only after explicit authorization):**

```sh
docker compose --profile live-test build live-evaluation
docker compose --profile live-test run --rm live-evaluation
```

**`live_comparison_v2` (frozen 2026-12-13; run once on 2026-12-13 after authorization; results in docs/STATUS.md. Any further live run needs a new freeze, because the ledger has moved).** This is a repeatability check of the same scenario, not a fresh benchmark; plan and numbers are in docs/STATUS.md. The proposed ceiling is 166,548 (at most 100,000 more tokens, or $0.45 at $4.50 per 1M). It is **not** authorized. Until `INVESTIGATION_LIVE_TOKEN_BUDGET` is changed with approval, the runner refuses (`budget cap 85000 != frozen 166548`). How it was frozen (no provider call; the ledger is read in a read-only session):

```sh
./scripts/live_plan.sh freeze --scenario susp-new-category-high-amount --model gpt-5.4-mini-2026-03-17 \
  --input-usd-per-mtok 0.75 --output-usd-per-mtok 4.50 --cap 166548 --charged 66548 \
  --note "..." --pricing-source "..."      # writes evaluation/live_comparison_v2.json (never overwrites v1)
./scripts/live_plan.sh plan --margin 0.15 --max-additional-usd 0.45  # per-path cap needed, refusals, spend check
```

Later authorized run, in order. Stop at the first step that does not match:

```sh
# 1. Read-only ledger check: expect 66,548 charged, 0 reserved, 0 unsettled.
docker compose run --rm --no-deps -T api sh -c "$LEDGER INVESTIGATION_LIVE_TOKEN_BUDGET=166548 python -m investigation.budget status"
# 2. Configuration still matches the manifest (code, prompts, tools, checks, corpus, limits).
./scripts/live_plan.sh check                       # expect "matches_manifest": true
# 3. With approval only: set INVESTIGATION_LIVE_TOKEN_BUDGET=166548 in .env.openai (prices stay 0.75 / 4.50).
# 4. Build the runner from this working tree, then run exactly once. The runner re-checks everything
#    (manifest, cap, ledger at 66,548 / 0) before it creates a provider.
docker compose --profile live-test build live-evaluation
docker compose --profile live-test run --rm live-evaluation
# 5. Afterwards (read-only): charged tokens and any unsettled calls.
docker compose run --rm --no-deps -T api sh -c "$LEDGER INVESTIGATION_LIVE_TOKEN_BUDGET=166548 python -m investigation.budget status"
```

The runner refuses before creating any provider unless the run is exactly the frozen one: layer `comparison` only, the frozen scenario, model, prices, versions, hashes, limits and cap, and the live ledger still at the frozen charged total with nothing reserved. The report classifies each run (`completed`, `insufficient_evidence`, `model_output_rejected`, `execution_limit`, `provider_or_infrastructure_failure`, `stopped_by_live_budget_or_ledger`); a pair with a budget/ledger stop or a provider/infrastructure failure is **not comparable** and is excluded from the comparative metrics. Each run's evidence snapshot, result, usage and ledger calls are written to `snapshots/<scenario>__<strategy>.json`, and its diagnostics (action log, tool arguments, rejections, finish reasons, per-call usage) to `diagnostics/`, in the report directory, before the harness cleans up; if an export fails, the run's rows are kept for recovery.

### Live investigation test (opt-in, paid; two runs in Phase 4, none since)

The only components that read `.env.openai` are the investigation worker and the one-off `live-investigation-test` runner. The API service never receives the key, and the runner refuses to start if the file is missing.

```sh
# 1. Create the git-ignored credentials file (do not paste the key into a shared terminal log):
cat > .env.openai <<'CONF'
OPENAI_API_KEY=<your key>
OPENAI_MODEL=<model ID>
OPENAI_LIVE_ENABLED=true
INVESTIGATION_LIVE_TOKEN_BUDGET=85000   # cumulative, including the 38,851 already charged
LIVE_LEDGER_DATABASE_URL=<DATABASE_URL with dbname=risklens_ledger>   # optional for the test runner (derived automatically)
OPENAI_INPUT_USD_PER_MTOK=<input price>
OPENAI_OUTPUT_USD_PER_MTOK=<output price>
CONF
chmod 600 .env.openai
# 2. Rebuild the runner image first. `docker compose run` reuses an existing image, which
#    would run older agent/prompt/tool code. Verify the versions it will use:
docker compose --profile live-test build live-investigation-test
docker run --rm --entrypoint python risklens-live-investigation-test -c "from investigation.versions import AGENT_VERSION; from investigation.prompts import PROMPT_VERSION; from investigation.tools import TOOL_SCHEMA_VERSION; print(AGENT_VERSION, PROMPT_VERSION, TOOL_SCHEMA_VERSION)"
# 3. Run exactly one investigation on a synthetic case in the risklens_test database:
docker compose --profile live-test run --rm live-investigation-test
# 4. Inspect the live ledger (separate database; survives test cleanup):
docker compose exec -T db psql -U risklens -d risklens_ledger -c "SELECT ledger_id, reserved_tokens, charged_tokens FROM ledger_accounts" -c "SELECT id, outcome, reserved_tokens, charged_tokens, settled FROM ledger_calls ORDER BY id DESC LIMIT 10"
```

The test passes when the run ends `completed` or `incomplete` with live usage recorded. A pass shows the live loop and validation work, not answer quality. With reasoning models, 1,200 output tokens per call may be too few. Raising `INVESTIGATION_MAX_OUTPUT_TOKENS_PER_CALL` raises every reservation by the same amount.


**Credentials.** `OPENAI_API_KEY` goes only in the git-ignored `.env.openai`, which only the investigation worker loads. The API container never receives it. Settings store it as a secret value that is never printed. LangSmith tracing is pinned off (`LANGSMITH_TRACING=false`).

## Monitoring (Phase 6, optional)

Metrics are off by default. Each RiskLens process serves Prometheus metrics on its own port when `METRICS_PORT` is set; the port is reachable only on the Compose network. Prometheus (127.0.0.1:9090) and Grafana (127.0.0.1:3000, read-only anonymous viewer, no login) run only with the `monitoring` profile.

```sh
METRICS_PORT=9100 docker compose up -d --wait api
METRICS_PORT=9100 INVESTIGATION_PROVIDER=fake docker compose --profile investigation up -d --build investigation-worker
METRICS_PORT=9100 docker compose --profile streaming up -d --build publisher case-consumer feature-worker   # optional
docker compose --profile monitoring up -d prometheus grafana jaeger
# Grafana: http://127.0.0.1:3000 (dashboard "RiskLens operations"); Prometheus: http://127.0.0.1:9090/targets
# Optional tracing: add RISKLENS_TRACING=otlp to the api and worker commands above; Jaeger UI: http://127.0.0.1:16686

# Turn it off again. Every service started with METRICS_PORT (or RISKLENS_TRACING) keeps its listener until
# it is itself recreated without it; recreating only the API leaves the worker exporting (verified).
docker compose --profile monitoring stop prometheus grafana jaeger
docker compose up -d --wait api
INVESTIGATION_PROVIDER=fake docker compose --profile investigation up -d investigation-worker   # your usual provider
docker compose --profile streaming up -d publisher case-consumer feature-worker                  # only if you started them
```

Compose recreates a service when its environment changes, so running the normal start command without `METRICS_PORT` is enough; `docker compose ps` and `docker inspect <container>` show the effective `METRICS_PORT`.

- **What the numbers are.** Counters and histograms are per process since it started. Outbox, job, queue-age, version-mismatch and per-call token gauges are read from the job database at scrape time. Live-ledger gauges come only from a worker running a live provider.
- **Tokens and cost.** Fake-provider tokens are estimates (`basis="estimated"`, `provider_class="fake"`). Live usage is `basis="reported"`. The ledger splits charges into reported usage, conservative charges and historical carry-over. `risklens_investigation_estimated_cost_usd` appears only when prices are configured and is an estimate, not a bill.
- **Labels** are bounded: route templates, status classes, decision, model status, reason codes, provider class, event type, consumer name. Never merchant, account, case, job or transaction IDs, keys or prompt text. `scripts/monitoring_check.sh` checks this on a live scrape.
- **Rate-based percentiles** need traffic across several scrapes; after a short burst they can be empty or NaN. Use the mean (sum/count) panels for short runs.
- **Tracing (optional).** Start the API and worker with `RISKLENS_TRACING=otlp` (endpoint `OTEL_EXPORTER_OTLP_ENDPOINT`, default `http://jaeger:4318`) and `docker compose --profile monitoring up -d jaeger`; open http://127.0.0.1:16686 and pick service `risklens-investigation-worker`. A trace runs from the API request through job creation into the worker (tools, retrieval, provider calls, validation). RiskLens spans pass an attribute allow-list (IDs, reason codes, counts). FastAPI also creates HTTP spans automatically; a sanitizing span processor rebuilds every span before export, keeping only allow-listed attributes, so the concrete `url.path` (which contains case and job IDs), query strings, client addresses, user agents and span events are dropped and the route template remains (`http.route` and the span name). Correlation IDs appear only as `job.id` and `case.id` attributes.
- **Controlled check (isolated, fake provider):** `./scripts/monitoring_check.sh` starts its own API, worker, Prometheus, Grafana and Jaeger against `risklens_test`, drives known traffic (including a traced `PROVIDER_DISABLED` failure), checks metric labels and trace attributes, screenshots the dashboard and writes `artifacts/monitoring/<timestamp>/`. It does not touch the development database or running services.
- **Troubleshooting.** A target is down when its service runs without `METRICS_PORT=9100`. `risklens_metrics_database_up 0` means the API could not read the job database for gauges (requests are unaffected).

## Analyst dashboard (Phase 5)

Upgrade an existing installation (data and volumes are kept; migration 006 only adds a status value, two nullable columns, constraints and an index; migration 007 adds one nullable column). Compose builds a separate image per service, so `docker compose build api` alone leaves the worker, publisher and consumers on old code:

```sh
docker compose --profile investigation --profile streaming build   # every RiskLens service image
docker compose run --rm api python -m app.database          # migrations 006-007
docker compose up -d --wait api
# If you run them: rebuild so the worker stores evidence snapshots and the publisher knows the feedback topic.
docker compose --profile investigation up -d --build investigation-worker
docker compose --profile streaming up -d --build publisher
```

- **Dashboard does not start: port 5173 in use.** Vite binds 127.0.0.1:5173 with `strictPort`. Run `npm run dev -- --port 5174` and open that port. Another app listening on `localhost:5173` over IPv6 can answer `http://localhost:5173` instead of the dashboard, so open `http://127.0.0.1:5173`.
- **Signing in.** Since Phase 7 the dashboard signs analysts in through OpenID Connect; merchant keys are no longer accepted in the browser. See "Analyst sign-in (Phase 7)" below.
- **"Not found for this merchant".** The case belongs to another merchant or does not exist. This is the API's tenant isolation (404), not a dashboard bug.
- **"This case was changed by another request".** A 409 `VERSION_CONFLICT`: someone saved a change after you loaded the case. Nothing of yours was written. Use **Load latest**, review, and act again.
- **Investigation stays queued and the dashboard says "No running worker can run this job" (or the worker logs "Not running … job …").** See "Jobs no worker will run (Phase 7)" below. A finished job that shows "did not use the versions it was requested for" was run by an outdated worker before the version check existed.
- **Investigation stays queued / "Stopped checking after N s".** No investigation worker is running, or it is busy. Polling backs off up to `VITE_POLL_MAX_MS` and stops after `VITE_POLL_TIMEOUT_MS`; reload the case to check again. Start a worker with `INVESTIGATION_PROVIDER=fake` for offline demos (see Investigations above). With no provider, jobs fail with `PROVIDER_DISABLED`, which the dashboard shows as a failed run.
- **Feedback events stay pending.** `case.disposition_changed` events wait in the outbox until the publisher runs (streaming profile). Dispositions themselves are already committed.
- **Polling and URL settings** are build-time Vite variables (`dashboard/.env.local`, git-ignored): `VITE_API_BASE_URL` (default `/api`), `VITE_POLL_INITIAL_MS` (1000), `VITE_POLL_MAX_MS` (10000), `VITE_POLL_TIMEOUT_MS` (300000), `VITE_PAGE_SIZE` (20). Never put a key in these: anything `VITE_*` is compiled into public JavaScript.

## Backup and restore (Phase 7)

Two databases hold state:
- **`risklens`:** transactions, cases, dispositions, audit records, jobs, analyst sessions, rate-limit counters and the retrieval index.
- **`risklens_ledger`:** paid-call accounting.

Back up both, with `pg_dump` in custom format. Keep dumps outside the repository in a private directory: `*.dump` and `backups/` are ignored by Git and Docker as a safety net, but the dumps contain all business data. Credentials stay in `.env`; nothing below prints them.

**Drill (repeatable, disposable).** Rerun it after any schema change:

```sh
./scripts/recovery_drill.sh        # needs the risklens-api and risklens-postgres images; ~30 s
KEEP_DUMPS=1 ./scripts/recovery_drill.sh   # keep the two dumps in the printed results directory
```

It creates its own source server, destination server and API (`risklens-drill-<id>-*`), and removes them at the end. It never touches the development stack or the real ledger. It:
- seeds the source and records the expected values;
- runs `pg_dump`, then restores into a fresh database on the other server;
- checks that a non-empty destination is refused and that a truncated dump fails without leaving anything behind;
- compares row-level fingerprints of 14 tables;
- verifies the restored case, attribution, investigation, audit record and merchant isolation through a real API;
- repeats the backup and restore with a disposable ledger (totals, rows, settlement, protections).

Results go to a private temporary directory (`summary.json`, `*-verify.json`, `events.log`). The exit code is 0 only if every check passed.

**Backup** (development Compose stack; the application can keep running, because `pg_dump` takes a consistent snapshot):

```sh
mkdir -p ~/risklens-backups && chmod 700 ~/risklens-backups
TS=$(date -u +%Y%m%dT%H%M%SZ)
docker compose exec -T db pg_dump -U risklens -d risklens        -Fc --no-owner > ~/risklens-backups/risklens-$TS.dump
docker compose exec -T db pg_dump -U risklens -d risklens_ledger -Fc --no-owner > ~/risklens-backups/risklens_ledger-$TS.dump
docker compose exec -T db pg_restore --list < ~/risklens-backups/risklens-$TS.dump > /dev/null && echo "archive readable"
```

Take the two dumps together and record the time: anything the ledger charged after `$TS` is missing from a restore (see "After a real recovery").

**Restore into a fresh, empty database.** Never restore over an existing database:

```sh
docker compose stop api investigation-worker publisher cases features 2>/dev/null   # no writers during recovery
docker compose exec -T db createdb -U risklens risklens_restored
# Must print 0; any other number means the target is not empty: stop.
docker compose exec -T db psql -U risklens -d risklens_restored -At -c "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_toast%' AND c.relkind IN ('r','v','m','S','p','f')"
docker compose exec -T db pg_restore -U risklens -d risklens_restored --exit-on-error --single-transaction --no-owner < ~/risklens-backups/risklens-<TS>.dump
```

`--exit-on-error --single-transaction` makes any error fail the whole restore and leave the target empty, as the drill checks with a truncated dump. Restore the ledger the same way, into a fresh `risklens_ledger_restored`. Then point the services at the restored databases: set the database name in `DATABASE_URL` and `LIVE_LEDGER_DATABASE_URL`, or restore on a new server under the original names.

**Verify before reopening:**
1. `docker compose run --rm api python -m app.database` should apply nothing and exit 0: the restored `schema_migrations` lists every migration, and a changed migration file would make it fail.
2. Start the API. `curl -fsS http://127.0.0.1:8000/health/ready` should print `{"status":"ready"}`.
3. Read a case you know with its merchant key: `GET /v1/cases/<id>` and `/history` should show the expected status, version, `disposition_by` and audit record. Another merchant's key should get 404.
4. With live workers still disabled, check the restored ledger read-only: `docker compose run --rm --no-deps -T api sh -c "$LEDGER python -m investigation.budget status"` (`$LEDGER` as defined under "Live-call budget rules", with the restored database name).

**After a real recovery: reconcile the ledger before enabling paid workers.** A restored ledger only knows the charges up to the backup. Calls made after it are missing, so the cumulative cap would otherwise allow that spending again.
1. Keep paid calls off until this is done: `OPENAI_LIVE_ENABLED=false`, or `INVESTIGATION_PROVIDER=fake`/`disabled` for the worker. The live comparison runner also refuses on its own, because the ledger no longer matches its frozen manifest.
2. Read the restored ledger's last call (`SELECT max(created_at) FROM ledger_calls`) and its charged total.
3. Find spending after that time. Use the provider's usage dashboard for that period, live `provider_calls` rows in the job database newer than it (if the job database was not restored from the same backup), and run reports under `artifacts/`.
4. Convert any unsettled reservations restored from an in-flight request into full charges: `python -m investigation.budget settle-stale`. This never frees budget.
5. Record the missing spending as one explicit, append-only adjustment. In one transaction:
   - `INSERT INTO ledger_adjustments (ledger_id, kind, tokens, source, note) VALUES ('openai-live', 'historical_carryover', <tokens>, 'recovery-<date>', '<evidence>')`;
   - `UPDATE ledger_accounts SET charged_tokens = charged_tokens + <tokens> WHERE ledger_id='openai-live'`.

   If the amount cannot be established, lower `INVESTIGATION_LIVE_TOKEN_BUDGET` to the restored charged total until it can. Never raise the cap to compensate.
6. Only then re-enable paid workers, and re-freeze any live comparison manifest.

## Container image scanning (Phase 7)

RiskLens builds two images, and CI scans each once:

| Image | Built from | Used by (Compose services) |
| --- | --- | --- |
| app | `Dockerfile` (python:3.12-slim, Debian 13) | `api`, `trainer`, `publisher`, `case-consumer`, `feature-worker`, `investigation-worker`, `live-investigation-test`, `live-evaluation` |
| db | `db/Dockerfile` (postgres:16-bookworm + pgvector, with gosu rebuilt from source; Debian 12) | `db` |

Third-party images used unchanged (Kafka, Redis, Dex, Prometheus, Grafana, Jaeger) are not built by RiskLens and are not scanned here.

**Run locally** (no registry push; reports in `artifacts/image-scan/<timestamp>/`, which is git-ignored):

```sh
./scripts/image_scan.sh                                       # build with --pull and scan both images; ~1 min warm
SCAN_ONLY="app=risklens-scan/app:local" ./scripts/image_scan.sh   # rescan an existing image without building
```

- **Tags:** images are built as `risklens-scan/app:<SCAN_TAG>` and `risklens-scan/db:<SCAN_TAG>` (default `local`), never the tags the development stack runs. `--pull` fetches the current base images, as a fresh CI runner does. It refreshes the local base tags, but not running containers.
- **Scanner:** Trivy **0.77.0**, run from `aquasec/trivy:0.77.0@sha256:6c905f47…` (version and digest pinned in the script). The vulnerability database is cached in the Docker volume `risklens-trivy-cache`; remove it with `docker volume rm risklens-trivy-cache`.
- **Reports:** for each image, `<image>.json` (Trivy JSON), `<image>.txt` (Trivy's table, rendered from the same JSON) and `summary.md` / `summary.json` (the policy result, with fixable and unfixed findings listed separately).

**Policy (CI job `image-scan`; chosen, as the spec names no scanner or severity policy):**
- **Fail (exit 2):** any HIGH or CRITICAL vulnerability with a fix available (Trivy status `fixed`), in OS or language packages.
- **Report only:** HIGH or CRITICAL findings without a fix (`affected`, `fix_deferred`, `will_not_fix`) are listed under "Unfixed (reported)" and do not fail.
- **Error (exit 1):** a failed build, a failed vulnerability-database download, a scanner error, or a missing or unreadable report. A scanner problem can never pass as "no findings".
- **Report upload:** CI writes `summary.md` to the job summary and uploads the whole report directory as the `image-scan-report` artifact (`actions/upload-artifact`, pinned to commit `cf430e03…`, v7.0.2), even when the scan fails.
- **No exclusions:** there is no ignore file. If one is ever needed, scope it to the CVE and the path, give it an expiry and a reason, and record it in docs/STATUS.md.

**When the scan fails:**
1. Open `summary.md`. Each fixable finding names the image, package, installed version and fixed version.
2. **Debian packages:** add the package to the `apt-get install --only-upgrade` line of that image's Dockerfile. It installs only the named packages' security updates and is a no-op once the base image includes them; remove entries then.
3. **Python packages:** update `requirements.in` / the lock files (`pip-audit` in `dependency-audit` covers the same).
4. Rebuild, rerun `./scripts/image_scan.sh`, and run the backend suite inside the new image.

**gosu in the db image.** The stock postgres image's `/usr/local/bin/gosu` is the official gosu 1.20 release, built with Go 1.24.6. It carried 26 HIGH/CRITICAL Go standard-library CVEs, and no newer official release exists. `db/Dockerfile` therefore compiles the **same upstream gosu 1.20 source** in a separate build stage and copies only the binary over the stock one, at the same path:
- **Source:** commit `29b939aa5bd4dc588af765b8248f6e39150d2565`, tarball SHA-256 `2b70da8a…`. Dependencies are verified by `go.sum` and the Go checksum database (`go mod verify`).
- **Toolchain:** Go **1.27.5** (`golang:1.27.5-bookworm`, pinned by digest), with `GOTOOLCHAIN=local` and `-mod=readonly`.
- **Flags:** upstream's: `CGO_ENABLED=0 -trimpath -ldflags '-d -w'`, giving a static binary.
- **Build checks:** the Go version in the binary and `gosu --version` (`1.20 (go1.27.5 …)`); the final stage then runs `gosu nobody true`.
- **Unchanged:** the stock `docker-entrypoint.sh` (byte-identical) and its `exec gosu postgres` privilege drop, PostgreSQL 16.16 and pgvector 0.8.7. The compiler is not in the final image.

**Refreshing gosu** (when a scan reports Go standard-library findings in `usr/local/bin/gosu` again, or a new gosu release appears):
1. **Check for a new official release:** `curl -fsS https://api.github.com/repos/tianon/gosu/releases/latest`. If the postgres image already ships it with a patched Go (`docker run --rm postgres:16-bookworm gosu --version`), delete the build stage and the `COPY` line and use the stock binary.
2. **New Go patch:**
   - Pick the newest supported Go release whose version is at or above every `fixed` version in the findings (`curl -fsS 'https://go.dev/dl/?mode=json'`).
   - `docker pull golang:<v>-bookworm` and read its digest with `docker image inspect golang:<v>-bookworm --format '{{index .RepoDigests 0}}'`.
   - Update the `FROM … AS gosu-build` line and the two `go1.27.5` checks in `db/Dockerfile`.
3. **New gosu version:**
   - Resolve the tag's commit: `curl -fsS https://api.github.com/repos/tianon/gosu/git/ref/tags/<v>`.
   - Download `https://github.com/tianon/gosu/archive/<commit>.tar.gz` twice and confirm both downloads have the same `shasum -a 256`.
   - Update `GOSU_VERSION`, `GOSU_COMMIT` and `GOSU_SOURCE_SHA256`, and review `go.mod` for dependency changes.
4. **Verify:**
   - `./scripts/image_scan.sh` (expect 0 fixable);
   - `./scripts/db_image_check.sh risklens-scan/db:local`: fresh init, previous-image data, uid 999, clean restart;
   - `DRILL_PG_IMAGE=risklens-scan/db:local ./scripts/recovery_drill.sh`;
   - for amd64 (CI's architecture): `docker build --platform linux/amd64 -t risklens-scan/db:amd64 db`, then `SCAN_ONLY="db=risklens-scan/db:amd64" ./scripts/image_scan.sh`.

**Drilling new images:** `DRILL_API_IMAGE=risklens-scan/app:local DRILL_PG_IMAGE=risklens-scan/db:local ./scripts/recovery_drill.sh` restores into, and serves from, the freshly built images.

## Docker is very slow or services turn unhealthy

Check `docker stats --no-stream`. All Compose projects share one Docker Desktop VM (here 15 CPUs and 8 GB). During Phase 3 verification, unrelated containers in other projects used most of the CPU and memory. Docker commands took minutes, and one PostgreSQL backend was terminated by signal 13, which triggered automatic crash recovery (no data lost; verified by checksums). Stop unrelated projects, or give Docker Desktop more resources, before measuring.

## Upgrading to Phase 7

Data and volumes are kept. Migration 011 adds the analyst tables (memberships, membership events, sessions, sign-in requests); migration 012 adds three nullable columns to `investigation_jobs` (`waiting_reason`, `waiting_detail`, `waiting_since`); migration 013 adds the rate-limit counter table `api_rate_limits`; migration 014 adds a partial index for counting unfinished jobs. None of them changes existing rows. With the rate limit on (the default), the API refuses to start until 013 is applied. Rebuild every RiskLens image so all services run the same code:

```sh
docker compose --profile investigation --profile streaming build
docker compose run --rm api python -m app.database          # migrations 011-014
docker compose up -d --wait api
```

## Analyst sign-in (Phase 7)

Analysts sign in individually through OpenID Connect (authorization code flow with PKCE; the API is the confidential client and validates the ID token's signature, issuer, audience, expiry, nonce and verified email). The API then keeps a **server-side session** in PostgreSQL and sets an HttpOnly, SameSite=Lax cookie (`risklens_session`); the browser never holds a token or key. Only a SHA-256 of the session token is stored. Unsafe requests need the session's CSRF token in `X-CSRF-Token`; sign-in state is bound to the browser that started it.

**Who can do what.** Access is per merchant: an analyst is a member of a merchant with role `viewer` or `analyst`. Merchant API keys remain service credentials for ingestion and automation.

| Permission | merchant API key (service) | viewer | analyst |
|---|---|---|---|
| submit and read transactions (`/v1/transactions`) | yes | no | no |
| read cases, evidence, history, overview, jobs | yes | yes | yes |
| request investigations, ask questions | yes | no | yes |
| change a case (disposition) | **no** | no | yes |

Requests are refused with 401 `NOT_SIGNED_IN` / `SESSION_EXPIRED`, 403 `FORBIDDEN` (role), 403 `NOT_A_MEMBER` (another merchant), 400 `MERCHANT_REQUIRED` (several memberships and no `X-RiskLens-Merchant`), or 400 when a request carries both a session and an API key. Another merchant's case is a 404, as before.

**Attribution.** New audit records name the individual: dispositions record `actor = {type: analyst, email, subject, issuer, role, merchant_id}` and `disposition_by = analyst:<email>`; investigation/question requests record `requested_by`. Earlier records keep their original merchant-key attribution (`merchant_api_key`, `merchant:<id>`) unchanged, and the dashboard shows them as "merchant API key … (no individual analyst recorded)".

**Sessions.** Idle timeout `SESSION_IDLE_MINUTES` (default 30), absolute lifetime `SESSION_ABSOLUTE_HOURS` (8). Sign out revokes the session server-side (the old cookie stops working at once). Signing out of RiskLens does not sign the user out of the identity provider. Revoking a membership takes effect on the analyst's next request; it does not end the session.

### Local setup (Dex, development only)

Dex (`ghcr.io/dexidp/dex:v2.46.1`, Compose profile `auth`) stands in for an organization's identity provider. One command generates its configuration, the OIDC client secret and three analysts with random passwords, and grants their memberships:

```sh
docker compose run --rm --no-deps -v "$PWD":/app api python scripts/setup_auth.py
docker compose --profile auth up -d dex
docker compose up -d --wait api                               # picks up .env.auth
cd dashboard && npm run dev                                    # http://127.0.0.1:5173
```

It writes `dex/config.local.yaml`, `.env.auth` and `dex/local-analysts.txt` (all git-ignored, mode 600; passwords are never printed): `viewer-a@risklens.test` (viewer, first merchant), `analyst-a@risklens.test` (analyst, first merchant) and `analyst-b@risklens.test` (analyst, second merchant). It refuses to overwrite them without `--force`, which also replaces the passwords. Open the dashboard at `http://127.0.0.1:5173` (the registered redirect URI), choose **Sign in** and use a line from `dex/local-analysts.txt`.

Manage memberships (each change is appended to `analyst_membership_events` with the operator's name):

```sh
docker compose run --rm api python -m app.analysts list
docker compose run --rm api python -m app.analysts grant --email ana@example.com --merchant demo-merchant-a --role viewer
docker compose run --rm api python -m app.analysts revoke --email ana@example.com --merchant demo-merchant-a
```

Troubleshooting (the dashboard shows the code from `?sign_in_error=`): `SIGN_IN_NOT_CONFIGURED` (503) — `.env.auth` missing or the API not recreated; `PROVIDER_UNREACHABLE` — Dex not running or `OIDC_INTERNAL_URL` wrong; `INVALID_STATE` — the sign-in link expired (10 min), was used twice, or was opened in another browser; `INVALID_ID_TOKEN` / `TOKEN_EXCHANGE_FAILED` — client secret or issuer mismatch (rerun `setup_auth.py --force`, then restart Dex and recreate the API); signed in but "no merchant membership" — grant one. Dex uses in-memory storage, so restarting it invalidates its signing keys; existing RiskLens sessions are not affected.

### Deployment requirements (not done here)

- A real OpenID Connect provider with verified emails; register the exact redirect URI `https://<dashboard host>/api/auth/callback`. Set `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` (from a secret manager), `OIDC_REDIRECT_URI`; `OIDC_INTERNAL_URL` only if the API reaches the provider at a different address.
- HTTPS only, with `SESSION_COOKIE_SECURE=true`; serve the dashboard and `/api` from one origin (the cookie is SameSite=Lax and the API sets no CORS headers).
- Membership management by named operators (`python -m app.analysts`), with periodic review of `analyst_membership_events`.
- Merchant API keys only on servers (ingestion), never in browsers; rotate them through `MERCHANT_API_KEYS`.
- Not implemented: single logout at the provider, multi-factor policy (delegated to the provider), an admin UI, expired-session cleanup (rows are kept; a periodic `DELETE FROM analyst_sessions WHERE expires_at < now() - interval '30 days'` is enough).

## Investigation job queue full (backpressure, Phase 7)

New investigations and questions are refused with 503 `QUEUE_FULL` once too many jobs are unfinished, so a slow, stopped or incompatible worker cannot accumulate an unbounded backlog. Settings are read by the API (`.env` or its environment) at startup:

| Setting | Default | Meaning |
| --- | --- | --- |
| `INVESTIGATION_QUEUE_MAX_PER_MERCHANT` | `20` | Unfinished jobs one merchant may have (1 – 10,000). |
| `INVESTIGATION_QUEUE_MAX_TOTAL` | `100` | Unfinished jobs across all merchants (1 – 100,000). |
| `INVESTIGATION_QUEUE_RETRY_AFTER_SECONDS` | `30` | `Retry-After` sent with `QUEUE_FULL` (1 – 3,600). |

- **Why these defaults (chosen; the spec gives no numbers):** one worker runs 2 jobs at a time (`INVESTIGATION_WORKER_CONCURRENCY`). A live investigation took 11–19 s per strategy, so 100 jobs is roughly 10–15 minutes of work for one worker. 20 per merchant keeps one merchant from taking the whole queue. Raise the total when you run more workers.
- **What counts:** status `queued` or `running`. That includes running jobs whose lease expired (their worker died) until a worker reclaims them or an operator cancels them, and queued jobs waiting for a compatible worker (`waiting_reason` `VERSION_MISMATCH` or `LEGACY_UNVERSIONED`).
- **When a slot frees:** when a job ends `completed`, `incomplete` or `failed`.
- **Admission:** serialized in PostgreSQL by a transaction-scoped advisory lock, so it is atomic across all API processes. For each submission, the API returns an existing job for the same request first (idempotency), then counts, then inserts the job and its audit record.
  - A refused submission writes nothing.
  - Workers, reads and transaction ingestion never take the lock.
  - Migration 014 adds a partial index on unfinished jobs so the count stays cheap.
- **When the queue is full:**
  1. `python -m investigation.admin waiting` lists unfinished jobs and why each waits.
  2. Jobs with a `waiting_reason` never run until a compatible worker exists. Fix the deployment (see the next section), or cancel the ones that should not run: `python -m investigation.admin cancel --job <id> --note "<why>"`. Cancelling frees the slot at once.
  3. Otherwise, start or scale workers (`INVESTIGATION_WORKER_CONCURRENCY`, or more worker containers), or raise the limits.
- **Monitoring:** `risklens_investigation_jobs_queue_full_total{kind, scope}` counts refusals (with `METRICS_PORT`); the existing job metrics show the backlog.
- **Upgrading:** apply migration 014 with the others: `docker compose run --rm api python -m app.database`.
- **Scope:** the evaluation harness creates jobs directly, not through the API, and is not limited.

## Jobs no worker will run (Phase 7)

A worker never claims a job requested for other agent/prompt/tool-schema versions than its own, and since Phase 7 it never claims **question jobs created before versions were recorded** (migration 007): nothing says which version they were asked for, and before Phase 7 any worker ran them. Such jobs keep status `queued` with no attempt used (no retry loop). The refusing worker records why on the job (`waiting_reason` = `VERSION_MISMATCH` or `LEGACY_UNVERSIONED`, with both version sets and `waiting_since`), appends one `investigation.waiting` / `question.waiting` audit record per reason and worker version, logs it once per process and counts it in `risklens_investigation_jobs_refused_total`. The dashboard shows the reason on the job.

Recovery, in order of preference:

```sh
# See every unfinished job and why it waits.
docker compose --profile investigation run --rm investigation-worker python -m investigation.admin waiting
# 1. Version mismatch caused by a stale worker image: rebuild the worker from the API's source.
docker compose --profile investigation up -d --build investigation-worker
# 2. A job that should not run (legacy unversioned question, retired version): cancel it, with a reason.
docker compose --profile investigation run --rm investigation-worker \
  python -m investigation.admin cancel --job <job_id> --note "legacy unversioned question"
```

Cancelling sets `failed` / `OPERATOR_CANCELLED`, stores the operator and note in the job result and an audit record, and keeps the row and its history. A job held by a live worker (running with an unexpired lease) cannot be cancelled. The analyst can then request a new investigation or ask again; the new job uses the current versions.

## Reliability check (Phase 7)

`scripts/reliability_check.sh` runs a bounded check on its **own disposable stack** (PostgreSQL, Redis, Kafka, API, publisher, case consumer, feature worker and a *fake* investigation worker in per-run containers on a per-run network, with memory limits). It does not use or touch the development stack or other projects, generates and never prints its merchant keys, and removes everything afterwards (`KEEP_STACK=1` keeps it for inspection and prints the removal command).

```sh
docker compose build api                              # the check runs the risklens-api image
sh scripts/reliability_check.sh                        # all phases, about 4 minutes
PHASES="kafka-outage" KEEP_STACK=1 sh scripts/reliability_check.sh
```

Phases: `baseline`, `kafka-outage` (Kafka paused 10 s), `restarts` (publisher, case consumer and feature worker restarted), `postgres-outage` (paused 5 s), `redis-outage` (paused 10 s), each under synthetic load with 10 % duplicate retries, followed by a bounded drain (outbox empty, every review/block decision has its case, every feature partition reports a fresh watermark); `feedback` (three concurrent dispositions per case: two identical, one conflicting); `jobs` (duplicate investigation requests while the worker restarts); `verify` (one row per idempotency key, one outbox event and one Kafka event per transaction, one case per review/block decision, no dead letters). Limits: `SECONDS_PER_PHASE` (30, max 120), `CONCURRENCY` (8, max 32), `RATE` (80 requests/s), `OUTAGE_SECONDS` (10). Before each phase it stops if the host 1-minute load exceeds `MAX_LOAD` (default: CPU count) or containers use more than `MAX_MEM_PCT` (85) % of Docker's memory. Results (JSON per phase, events and full service logs) go to a temporary directory it prints. Results are local measurements on a shared laptop, not capacity figures; see docs/STATUS.md.

### Sustained load and recovery (Phase 7, spec item 3)

`MODE=sustained` runs one open-loop sustained run on the same disposable stack, with the **HTTP rate limiter on** (the API default, 1,200 requests per 60 s per merchant), instead of the phases above. The driver is `scripts/sustained_load.py`. Run it from an image built from the working tree, so the development `risklens-api` image is not touched:

```sh
docker build -t risklens-rel/api:local .
# Smoke test: the only size allowed on the shared Docker VM (~3 minutes; steady state <= 120 s)
MODE=sustained RELIABILITY_IMAGE=risklens-rel/api:local ./scripts/reliability_check.sh
# Sustained measurement: on a dedicated or approved host only
SUSTAINED_APPROVED_HOST=1 MODE=sustained RELIABILITY_IMAGE=risklens-rel/api:local \
  WARMUP_SECONDS=60 STEADY_SECONDS=1800 PAUSE_SECONDS=30 RECOVERY_SECONDS=120 MAX_LOAD=<host CPUs> \
  ./scripts/reliability_check.sh
```

- **Workload** (defined before running):
  - 4 merchants × `RATE_PER_MERCHANT` (12) requests/s = **48 requests/s offered**. That is 60% of each merchant's rate limit, so any 429 is unexpected and visible.
  - Fixed open-loop schedule, mix 84% new transactions, 5% idempotent retries, 10% reads (case list and transaction by ID), 1% investigation requests (20% of them repeat an earlier case).
  - 32 client threads, 10 s request timeout; rules-only scoring, API pool 5, one uvicorn worker, fake investigation worker (2 jobs at a time).
  - Phases: warm-up, steady state, a pause of the **case consumer** (`docker pause`) while traffic continues, recovery, then drain (bounded at 180 s).
  - `STEADY_SECONDS` above 120 is refused unless `SUSTAINED_APPROVED_HOST=1`.
- **Measured:**
  - offered and achieved requests/s;
  - status counts, timeouts, and expected refusals (`QUEUE_FULL`) versus unexpected responses;
  - p50/p95/p99/max latency per request kind;
  - **client dispatch lateness** (actual minus scheduled send time).
  - **Sampled every second:** unpublished outbox events, review cases behind, the case consumer's **processing backlog** (topic high watermark minus events it has processed), Kafka **committed lag** for both consumer groups (it trails processing because commits are asynchronous), and investigation queue depth.
  - Steady-state and recovery figures are computed for separate windows.
- **Pass criteria:**
  - achieved ≥ 95% of offered;
  - 0 unexpected responses, 0 timeouts, 0 rate-limited requests;
  - dispatch lateness p99 ≤ 100 ms;
  - new-transaction p99 ≤ 250 ms;
  - steady backlog and committed lag ≤ 250, with no upward trend;
  - processing and committed lag caught up (≤ 25) within 60 s of resuming;
  - drained after traffic; 0 dead letters.
- **Reconciliation:** `verify` (every accepted key stored exactly once, one decision event each and none duplicated on the topic, one case per review/block decision, 0 dead letters) and `verify-jobs` (one job per requested case, duplicate requests got the same job, every accepted job ID exists, all completed).
- **Results:** `sustained.json` (report and criteria), `sustained-requests.jsonl`, `sustained-samples.json`, `verify*.json`, `stats-steady.txt`, `events.log`, and `diagnostics.txt` if the run timed out or failed, in the printed results directory.
- **Exit code:** 0 only when every criterion and both reconciliations pass. The driver is stopped after traffic plus 300 s (`timeout -s INT`), and diagnostics are captured.

## Before public deployment

Done locally in Phase 7: individual analyst sign-in with per-merchant roles (needs a real identity provider and HTTPS to deploy, see above), dependency vulnerability scans in CI. Still to add: TLS, rate limits, request size limits, PostgreSQL connection pooling (the API opens one connection per request), bounded request/worker concurrency and backpressure, secret management, backup/restore verification, container scanning, durable tracing. Keep the database private. Use only synthetic/anonymized authorized data.

## AWS later

Use a dedicated budget and resource tags. Confirm credit expiry and eligible services in the account. Estimate compute, storage, public IPv4, logs, and transfer before deployment. OpenAI API usage is a separate budget. Tear down demo resources and inspect retained disks, snapshots, addresses, and logs. Record actual cost from billing rather than promising a fixed total.

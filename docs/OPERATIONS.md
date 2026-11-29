# Operations and troubleshooting

## Docker cannot connect

Start Docker Desktop and wait until its engine is ready. Run `docker version` and `docker compose version`. The supplied Docker image targets Python 3.12 and supports the normal arm64/amd64 base-image workflow.

## API is unhealthy

Run `docker compose logs --tail=100 api` and `docker compose logs --tail=100 db`. Confirm the migration command completed. Run `docker compose run --rm api python -m app.database` if the schema is missing.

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

Check `docker compose --profile streaming logs publisher case-consumer feature-worker`. Rows with `last_publish_error` show failed deliveries; they are retried with backoff. Messages that can never be processed are in `consumer_dead_letters` and do not block their partition. On a busy host, consumers process about 150 messages per second, because each message's offset is committed synchronously after its database or Redis work.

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
- **Reservations are atomic.** They are taken under a row lock on `live_token_budget`, so concurrent jobs and workers cannot spend the same budget.
- **After the request, the reservation is replaced by a charge:**

  | Outcome | Charge |
  |---|---|
  | Success with reported usage | input + output tokens (output includes reasoning) |
  | `rate_limited`, `auth`, `bad_request` | 0 (the provider refused the request) |
  | Timeouts, connection errors, 5xx, unexpected errors, success without usage | the full reservation (the request may have been processed and billed) |

- **Worker restarts.** The ledger is in PostgreSQL. A reservation left by a crashed worker stays counted (`settled = false`). `python -m investigation.budget settle-stale` turns old ones into charges and never frees budget.
- Check the state with `docker compose run --rm --no-deps api python -m investigation.budget status`.

Measured reservations for one five-request investigation (from a stored fake-provider run with the default limits): 7,594, 10,316, 18,343, 21,948 and 24,999 tokens. Actual usage is lower (the input sent was 68.8 KB of JSON). A 60,000-token budget therefore covers **about one investigation**, not several. The peak need is about 40,000 (tokens already charged plus the final reservation), and the worst case if every call ended ambiguously is 83,200, so the budget stops the run first.

**Maximum spend for a budget B** is at most B × max(input price, output price) per token, because the budget caps the tokens that can be charged. For B = 60,000 and a model priced at $1 / $5 per 1M input / output tokens, the cap is $0.30; a typical completed run would use roughly 20,000–26,000 tokens (about $0.03–0.06 at those prices). Use the actual prices of the model you choose.

### Live investigation test (opt-in, paid; not run yet)

The only components that read `.env.openai` are the investigation worker and the one-off `live-investigation-test` runner. The API service never receives the key, and the runner refuses to start if the file is missing.

```sh
# 1. Create the git-ignored credentials file (do not paste the key into a shared terminal log):
cat > .env.openai <<'CONF'
OPENAI_API_KEY=<your key>
OPENAI_MODEL=<model ID>
OPENAI_LIVE_ENABLED=true
INVESTIGATION_LIVE_TOKEN_BUDGET=60000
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
# 4. Inspect the ledger the live test charged (it runs in the risklens_test database):
docker compose exec -T db psql -U risklens -d risklens_test -c "SELECT reserved_tokens, charged_tokens FROM live_token_budget"
```

The test passes when the run ends `completed` or `incomplete` with live usage recorded. A pass shows the live loop and validation work, not answer quality. With reasoning models, 1,200 output tokens per call may be too few. Raising `INVESTIGATION_MAX_OUTPUT_TOKENS_PER_CALL` raises every reservation by the same amount.


**Credentials.** `OPENAI_API_KEY` goes only in the git-ignored `.env.openai`, which only the investigation worker loads. The API container never receives it. Settings store it as a secret value that is never printed. LangSmith tracing is pinned off (`LANGSMITH_TRACING=false`).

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
- **"That API key was not accepted."** The dashboard proxies `/api` to `RISKLENS_API_URL` (default `http://127.0.0.1:8000`). Check the API is healthy and that the key is one of the `MERCHANT_API_KEYS` in `.env`. Reloading the page signs out by design (the key is held in memory only).
- **"Not found for this merchant".** The case belongs to another merchant or does not exist. This is the API's tenant isolation (404), not a dashboard bug.
- **"This case was changed by another request".** A 409 `VERSION_CONFLICT`: someone saved a change after you loaded the case. Nothing of yours was written. Use **Load latest**, review, and act again.
- **Investigation stays queued and the worker logs "Not running … job …: requested for …".** The job was requested for different agent/prompt/tool-schema versions than the worker runs (usually a stale worker image). Workers never claim such jobs, so no attempt is used and nothing retries. Rebuild and recreate the worker from the same source as the API (`docker compose --profile investigation up -d --build investigation-worker`); it then runs the job. A finished job that shows "did not use the versions it was requested for" was run by an outdated worker before this check existed.
- **Investigation stays queued / "Stopped checking after N s".** No investigation worker is running, or it is busy. Polling backs off up to `VITE_POLL_MAX_MS` and stops after `VITE_POLL_TIMEOUT_MS`; reload the case to check again. Start a worker with `INVESTIGATION_PROVIDER=fake` for offline demos (see Investigations above). With no provider, jobs fail with `PROVIDER_DISABLED`, which the dashboard shows as a failed run.
- **Feedback events stay pending.** `case.disposition_changed` events wait in the outbox until the publisher runs (streaming profile). Dispositions themselves are already committed.
- **Polling and URL settings** are build-time Vite variables (`dashboard/.env.local`, git-ignored): `VITE_API_BASE_URL` (default `/api`), `VITE_POLL_INITIAL_MS` (1000), `VITE_POLL_MAX_MS` (10000), `VITE_POLL_TIMEOUT_MS` (300000), `VITE_PAGE_SIZE` (20). Never put a key in these: anything `VITE_*` is compiled into public JavaScript.

## Docker is very slow or services turn unhealthy

Check `docker stats --no-stream`. All Compose projects share one Docker Desktop VM (here 15 CPUs and 8 GB). During Phase 3 verification, unrelated containers in other projects used most of the CPU and memory. Docker commands took minutes, and one PostgreSQL backend was terminated by signal 13, which triggered automatic crash recovery (no data lost; verified by checksums). Stop unrelated projects, or give Docker Desktop more resources, before measuring.

## Before public deployment

Add TLS, analyst identity and role checks, rate limits, connection pooling, observability, secret management, backup/restore verification, dependency/container scanning, and bounded request/worker concurrency. Keep the database private. Use only synthetic/anonymized authorized data.

## AWS later

Use a dedicated budget and resource tags. Confirm credit expiry and eligible services in the account. Estimate compute, storage, public IPv4, logs, and transfer before deployment. OpenAI API usage is a separate budget. Tear down demo resources and inspect retained disks, snapshots, addresses, and logs. Record actual cost from billing rather than promising a fixed total.

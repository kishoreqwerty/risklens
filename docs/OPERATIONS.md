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

## Docker is very slow or services turn unhealthy

Check `docker stats --no-stream`. All Compose projects share one Docker Desktop VM (here 15 CPUs and 8 GB). During Phase 3 verification, unrelated containers in other projects used most of the CPU and memory. Docker commands took minutes, and one PostgreSQL backend was terminated by signal 13, which triggered automatic crash recovery (no data lost; verified by checksums). Stop unrelated projects, or give Docker Desktop more resources, before measuring.

## Before public deployment

Add TLS, analyst identity and role checks, rate limits, connection pooling, observability, secret management, backup/restore verification, dependency/container scanning, and bounded request/worker concurrency. Keep the database private. Use only synthetic/anonymized authorized data.

## AWS later

Use a dedicated budget and resource tags. Confirm credit expiry and eligible services in the account. Estimate compute, storage, public IPv4, logs, and transfer before deployment. OpenAI API usage is a separate budget. Tear down demo resources and inspect retained disks, snapshots, addresses, and logs. Record actual cost from billing rather than promising a fixed total.

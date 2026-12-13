# RiskLens

RiskLens is a payment-risk and fraud investigation platform. It evaluates incoming transactions, explains why a payment was flagged, and gives an analyst the evidence to decide what to do next. Payment actions in the demo are simulated.

## A case from start to finish

In the demo, a **$5,000 payment** reaches the configured block threshold. Here’s what happens next.

1. **Record the decision.** The API stores the transaction, the simulated block and the rule that triggered it. A repeated submission with the same idempotency key returns the original decision.
2. **Open the case.** An analyst signs in and sees the payment, the original decision and the account’s recent activity. The dashboard distinguishes evidence available at decision time from information retrieved later.
3. **Investigate the flag.** On request, a background agent looks up evidence and relevant fraud playbooks. Its report cites the records behind its findings and identifies missing information.
4. **Record the analyst’s judgment.** The analyst can escalate the case, label it or close it. The audit history records who acted and what changed. The original payment decision remains available for review.

## Measured results

| Test | Result |
|---|---|
| Sustained API traffic | **48 mixed requests/s for 30 minutes** across four merchants, with rate limiting enabled. All **86,400** steady-state requests completed. New transactions had **12.56 ms client-side p99 latency**. |
| Recovery under traffic | A 30-second pause of the case consumer produced a backlog of **1,203 events**. Processing caught up **0.7 s** after resume. Kafka’s reported lag caught up after **9.7 s**. |
| End-to-end reconciliation | Across the full run, including warm-up and recovery, **81,125 accepted transactions** produced **81,125 distinct published events** and **12,142 expected cases**. All **768** new investigation jobs completed. |
| Live AI evaluation | On one previously examined case, the fixed baseline and ReAct agent each covered all required evidence. The baseline used **2 calls in 11.5 s** and ReAct used **7 calls in 18.4 s**. Combined estimated cost was **$0.0552**. |

The load test used a local Docker VM with 15 CPUs and 7.7 GiB of memory, rules-only scoring and the offline investigation provider. Its latency figures describe transaction requests at the tested load. The live AI comparison was a separate experiment. [Full measurements](docs/STATUS.md) · [Evaluation methodology](docs/EVALUATION.md)

## Architecture

<img src="docs/risklens-architecture.png" alt="RiskLens architecture showing the merchant API and analyst dashboard, payment scoring, Kafka workers, investigation agent, databases, monitoring and evaluation" width="100%">

**Payment decisions.** FastAPI accepts merchant requests and applies the configured risk policy. PostgreSQL stores the transaction, decision and an outgoing event together. A publisher sends the event to Kafka. The case worker writes flagged cases to PostgreSQL, while the feature worker updates account features in Redis.

**Model scoring.** The default local configuration uses rules. With a model bundle enabled, XGBoost produces a fraud score and Isolation Forest records an anomaly score in shadow mode. Operators can compare a candidate model against the serving model on identical features, promote a validated bundle and roll back while preserving historical scores.

**AI investigations.** The React dashboard submits investigation jobs through the API. A LangGraph ReAct worker claims compatible jobs from PostgreSQL and chooses which tools to call for transaction evidence, account history, risk indicators and playbook guidance. It validates structured answers and checks citations. Live OpenAI requests reserve tokens against a separate durable ledger. The offline provider supports development and repeatable tests.

**Access and operations.** Analysts sign in through OpenID Connect, with Dex used locally. Merchant membership and role determine which cases they can view or change. Prometheus and Grafana expose service metrics, while OpenTelemetry and Jaeger trace requests across the API and worker. [Architecture details](docs/ARCHITECTURE.md)

## Run locally

Use Docker Compose for the backend and Node.js with npm for the dashboard. Start in the repository root. For a fresh checkout, follow the environment setup in the [operations guide](docs/OPERATIONS.md) and the [local sign-in guide](dex/README.md) for Dex and demo accounts.

**Start the database and API**

```sh
docker compose up -d --wait db
docker compose build api
docker compose run --rm --no-deps api python -m app.database
docker compose up -d --wait api
curl -fsS http://127.0.0.1:8000/health/ready
```

A ready API returns `{"status":"ready"}`. To investigate cases locally, start the offline worker:

```sh
INVESTIGATION_PROVIDER=fake docker compose --profile investigation up -d --build investigation-worker
```

**Open the dashboard**

```sh
cd dashboard
npm ci
npm run dev -- --host 127.0.0.1 --port 5173 --strictPort
```

Open **http://127.0.0.1:5173** using the address registered for local sign-in. With demo cases loaded, choose **Case queue**, open a flagged case and select **Start investigation** using an analyst account. Viewer accounts can inspect the case and its evidence. The operations guide covers demo data, streaming services and optional monitoring.

## Reproduce the checks

Run these from the repository root after completing the relevant setup in the operations guide.

| Command | What it verifies |
|---|---|
| `./scripts/run_evaluation.sh` | Runs the offline investigation evaluation against the test database and reports evidence coverage, answer checks and retrieval metrics. |
| `./scripts/recovery_drill.sh` | Restores an application database and a disposable budget ledger, then checks records, API access and accounting protections. |
| `./scripts/model_promotion_drill.sh` | Exercises promotion, rollback and candidate shadow scoring on a disposable stack. |
| `MODE=sustained ./scripts/reliability_check.sh` | Runs the short reliability workload by default. The operations guide documents the dedicated-host configuration for a 30-minute measurement. |

For endpoint definitions and examples, see the [API reference](docs/API.md). For implementation status, test conditions and known limitations, see the [project status](docs/STATUS.md).

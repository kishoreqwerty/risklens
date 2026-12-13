# API contract

Every `/v1` endpoint requires a principal (Phase 7):

- **Service:** `X-API-Key`. The server derives the merchant from the key; client-supplied merchant IDs are not accepted. For ingestion and automation.
- **Analyst:** the `risklens_session` cookie set by `GET /auth/callback` after OpenID Connect sign-in. The merchant is chosen with `X-RiskLens-Merchant` among the analyst's memberships (optional with exactly one). Unsafe methods also need `X-CSRF-Token` (from `/v1/whoami`).

A request carrying both is rejected (400). Each endpoint requires one permission:

| Permission | Endpoints | service | viewer | analyst |
|---|---|---|---|---|
| `transactions:submit` | `POST /v1/transactions` | yes | no | no |
| `transactions:read` | `GET /v1/transactions…` | yes | no | no |
| `data:read` | overview, summaries, cases, evidence, history, job lists and views | yes | yes | yes |
| `jobs:start` | `POST …/investigations`, `POST …/questions` | yes | no | yes |
| `cases:dispose` | `POST …/disposition` | no | no | yes |

Errors use `{"detail": {"code", "message"}}`: 401 `NOT_SIGNED_IN`, 401 `SESSION_EXPIRED`, 403 `FORBIDDEN` (role), 403 `CSRF`, 403 `NOT_A_MEMBER`, 400 `MERCHANT_REQUIRED`. An invalid API key is 401 as before; another merchant's resource is 404.

## Analyst sign-in (Phase 7)

- `GET /auth/login?return_to=/path` → 302 to the identity provider (authorization code + PKCE S256, state and nonce). `return_to` must be a relative path. 503 `SIGN_IN_NOT_CONFIGURED` or `PROVIDER_UNREACHABLE`.
- `GET /auth/callback?code=&state=` → validates state (single use, 10 minutes, bound to the browser by a short-lived cookie), exchanges the code, validates the ID token (signature via JWKS, issuer, audience, expiry, nonce, `email_verified`), creates a session, sets the HttpOnly SameSite=Lax cookie and redirects to `return_to`. Failures redirect to `/?sign_in_error=<code>` (`PROVIDER_REFUSED`, `INVALID_STATE`, `TOKEN_EXCHANGE_FAILED`, `INVALID_ID_TOKEN`, `EMAIL_NOT_VERIFIED`, `PROVIDER_UNREACHABLE`); provider details are logged, never shown.
- `POST /auth/logout` (needs `X-CSRF-Token` when a session exists) revokes the session server-side and clears the cookie.

## POST /v1/transactions

Headers include `X-API-Key` and `Idempotency-Key`.

```json
{
  "external_id": "demo-payment-001",
  "account_id": "account-001",
  "amount_minor": 2500,
  "currency": "USD",
  "merchant_category": "retail",
  "occurred_at": "2026-11-28T12:00:00Z"
}
```

2500 USD minor units represents $25.00. First submission returns 201. A matching retry returns 200 with `Idempotency-Replayed: true`. Changed payload or duplicate external ID under a new key returns 409. Invalid credentials return 401; malformed data returns 422; database availability failures return 503. Retry a 503 with the same payload and key. A body over the size limit returns 413, and a merchant over its rate limit gets 429 with `Retry-After` (see "Request limits"); neither writes anything.

The response contains transaction_id, external_id, decision, action_mode, reason_codes, rules_version, rules_digest, created_at, and model_assessment. All actions are simulated. The first eight fields keep their Phase 1 meanings.

### model_assessment

Added in API 0.2.0. It is `null` on decisions stored before model scoring existed, and those decisions are returned unchanged.

```json
"model_assessment": {
  "status": "scored",
  "model_version": "fraud-txn-features-v1-…",
  "feature_schema_version": "txn-features-v1",
  "feature_as_of": "2026-11-28T12:00:00.123456Z",
  "fraud_probability": 0.0123,
  "fraud_review_threshold": 0.0325,
  "anomaly_score": 0.41,
  "anomaly_policy_enabled": false,
  "fallback_reason": null
}
```

| status | Meaning | fallback_reason values |
|---|---|---|
| `scored` | Features computed from prior information; XGBoost scored | null |
| `unavailable` | No usable model | `MODEL_NOT_CONFIGURED`, `MODEL_LOAD_FAILED`, `MODEL_SCORING_ERROR` |
| `stale_features` | History may be incomplete: the event is more than MODEL_FEATURE_MAX_LAG_SECONDS ahead of the feature snapshot, or (Redis source) the store is unreachable, not initialized, missing a partition watermark, or has not applied all of the account's committed events | `FEATURE_SNAPSHOT_BEHIND_EVENT`, `FEATURE_STORE_UNAVAILABLE`, `FEATURE_STORE_NOT_INITIALIZED`, `FEATURE_WATERMARK_MISSING`, `FEATURE_PIPELINE_BEHIND` |
| `invalid_features` | The transaction or its history is outside the feature contract | `CURRENCY_NOT_IN_FEATURE_CONTRACT`, `CATEGORY_NOT_IN_TRAINING_VOCABULARY`, `HISTORY_LIMIT_EXCEEDED`, `HISTORY_ROW_INVALID`, `NON_FINITE_FEATURE`, `OUTSIDE_FEATURE_RETENTION` (Redis source) |

`fraud_probability` and `anomaly_score` are `null` whenever they were not computed; they are never reported as zero. `anomaly_score` can also be null on a scored assessment if only the Isolation Forest failed. It is an anomaly score (higher is more unusual), not a probability. `fraud_probability` is an uncalibrated XGBoost score; `fraud_review_threshold` is the cut-off used. `model_version` and `feature_schema_version` are present whenever a bundle is loaded. `feature_as_of` is the time of the history snapshot. `feature_source` (`postgres` or `redis`, added in Phase 3; absent on earlier decisions) names where history came from. For the Redis source, `feature_as_of` is the applied watermark: every event Kafka appended before it has been applied.

### Decision policy

1. Rules run first. Rule-triggered review/block outcomes and reason codes are never changed.
2. When `status` is `scored`, an otherwise allowed transaction with `fraud_probability >= fraud_review_threshold` becomes `review` with reason code `MODEL_FRAUD_SCORE_REVIEW`.
3. The anomaly score is in shadow mode (`anomaly_policy_enabled: false`): recorded, never used for the decision.
4. Any other status uses the rule decision unchanged (rule-only fallback). The reason is in `fallback_reason`, not `reason_codes`.
5. The model never blocks.

A retry with the same idempotency key and payload returns the decision exactly as first stored, including its model_assessment, even if the model or configuration has changed since. Retries are not re-scored.

## GET /v1/transactions/{transaction_id}

Returns the saved decision. Unknown IDs and another merchant's IDs return 404.

## GET /v1/transactions?limit=20&offset=0

Merchant-scoped recent decisions. limit is 1–100. Offset pagination is adequate for the initial API; switch to stable cursor pagination for live dashboard feeds.

## Cases and investigations (Phase 4)

Authenticated as described at the top (reading needs `data:read`; starting jobs needs `jobs:start`). The merchant comes from the key or the analyst's selected membership; cases, jobs and evidence of other merchants return 404. Job request audit records include `requested_by` (the analyst, or the merchant key). Investigations are asynchronous. Starting one only records a job, which a separate worker runs. They never change payment decisions, case status or analyst dispositions, and they perform no financial actions.

### GET /v1/cases and GET /v1/cases/{case_id}

Merchant-scoped review cases (Phase 3) with: `decision`, `simulated_action`, `reason_codes`, rule and model provenance, `case_status` and `analyst_disposition`.

Phase 5 added fields (additive): `external_id`, `version`, `disposition_by`, `disposition_at`, `closed_at`, `merchant_category`, `occurred_at`, `amount_minor`, `amount_major`, `currency` (and `amount_major_note` when a currency's precision is not configured), `allowed_actions` and `latest_investigation` (`job_id`, `status`, `status_reason`, `provider`, or null).

Query parameters, all optional:
- `status`: `open | in_review | escalated | closed`
- `decision`: `review | block`
- `disposition`: `confirmed_fraud | legitimate | inconclusive | unlabeled`
- `investigation`: `none | queued | running | completed | incomplete | failed` (status of the latest investigation)
- `sort`: `created_desc` (default) `| created_asc | amount_desc | amount_asc`
- `limit` 1–100 (default 20), `offset` 0–10000

The `X-Total-Count` response header holds the number of matching cases.

### POST /v1/cases/{case_id}/investigations

- Idempotent: returns 202 for a new job, and 200 with the same job for every later request for the same case and agent/prompt version.
- Records an `investigation.requested` audit event.
- A **new** job is refused with 503 `QUEUE_FULL` while the job queue is full (see "Job queue limits" below). A repeat of an existing request still returns 200 with its job.

### GET /v1/cases/{case_id}/investigations/{job_id}

| Field | Meaning |
|---|---|
| `status` | `queued`, `running`, `completed`, `incomplete` or `failed` |
| `status_reason` | `OK`, or an actionable reason (table below) |
| `waiting_reason`, `waiting_detail`, `waiting_since` | Phase 7: set while a waiting job is refused by the running worker: `VERSION_MISMATCH` (detail: requested and worker versions) or `LEGACY_UNVERSIONED` (a question created before versions were recorded; never run automatically). Cleared when a worker claims the job. An operator-cancelled job is `failed` / `OPERATOR_CANCELLED` |
| `versions` | what actually ran: agent, prompt (version and SHA-256), tool schema (version and SHA-256), provider, model, live flag, retrieval index, corpus document versions, limits, library versions. Empty until a worker claims the job |
| `requested_versions` | what the API requested: `agent_version`, `prompt_version`, `tool_schema_version`. Recorded at creation since migration 007 (`requested_versions_recorded: true`). For older investigation jobs it is derived from the idempotency key, which names agent and prompt only (`requested_versions_recorded: false`); older question jobs have null |
| `usage` | rounds, tool calls, provider calls, retries, repairs, input and output tokens (`tokens_are_estimates` is true for the fake provider), estimated cost when prices are configured, elapsed time, resumed |
| `actions` | per step: tool, arguments, duration, returned evidence IDs, error code |
| `result` | `{result, validation}`; on rejected or failed runs, `detail` and possibly `rejected_submission` |

`result.result` holds:
- `case_id`, `outcome` (`complete` or `insufficient_evidence`), `summary`;
- `observed_signals[{signal, evidence_ids}]`, `evidence_references`, `plausible_legitimate_explanations[{explanation, evidence_ids}]` (phrased as possibilities), `conflicting_evidence[{description, evidence_ids (at least 2)}]` (optional);
- `recommended_analyst_checks`, `missing_information`, `limitations`.

**Outcome semantics (result schema `investigation-result-v2`).** Completion is about the workflow, not certainty about fraud.

| `outcome` / status | Meaning |
|---|---|
| `complete`, status `completed` | The required evidence was retrieved and summarized, with limitations and unresolved questions recorded. No fraud verdict is required. Uncertain or conflicting evidence (described in `conflicting_evidence`) is a normal complete result for analyst review. |
| `insufficient_evidence`, status `incomplete` (`INSUFFICIENT_EVIDENCE`) | Required evidence was unavailable or unusable, so the task could not be done |

The application checks required-evidence availability against the evidence IDs the tools actually returned:
- `complete` without the required evidence is rejected with a repair listing the tools to call, then ends `REQUIRED_EVIDENCE_MISSING`.
- `insufficient_evidence` while all required evidence is present is rejected with a repair explaining that uncertainty about fraud is not insufficient evidence, then ends `MODEL_REPORTED_INSUFFICIENT_EVIDENCE`.

| Request | Required evidence (tools) | Optional |
|---|---|---|
| investigation | decision and request (`get_transaction_evidence`), account history (`get_account_history`) | fraud patterns, guidance |
| question `explain_decision` | decision, request | fraud patterns |
| question `account_activity` | decision, request, history | |
| question `pattern_check` | decision, request, fraud patterns | history |
| question `guidance` | decision, request, guidance (`retrieve_guidance`) | |

`validation` reports:
- the schema and case ID checks, and that every cited evidence ID was returned by a tool during this run;
- whether the decision evidence was retrieved;
- `money_mentions_checked` and `money_mentions_match_evidence`: every money amount in the text must equal an `amount_major` value with the same currency returned by a tool;
- `guidance_retrieved`, with a `guidance_note` when no playbook was retrieved;
- `required_evidence`, `required_evidence_missing` and `required_tools_that_reported_errors`.

These checks show where cited facts and amounts came from. They do not prove that claims are supported or that other statements are correct, so analyst review is required.

Truncation is detected from the provider-reported stop reason (`finish_reason = "length"`), not inferred from invalid JSON. The repair message states the output limit and asks for a compact result: a summary of at most 600 characters and at most 3 items per list.

Guidance retrieval is optional except for `guidance` questions: the model decides whether to call `retrieve_guidance`. If none was retrieved, a sentence that positively refers to playbooks or guidance is rejected (`UNRETRIEVED_GUIDANCE_CLAIM` after repairs). Stating that guidance was not retrieved or unavailable is allowed.

History novelty is scoped to the retrieved window: the indicators are `category_not_seen_in_window` and `amount_far_above_window_median`, each carrying a `scope` note.

| status | status_reason |
|---|---|
| completed | `OK` |
| incomplete | `ROUND_LIMIT`, `TIME_LIMIT`, `OUTPUT_TOKEN_BUDGET`, `INPUT_TOKEN_BUDGET`, `MALFORMED_MODEL_OUTPUT`, `OUTPUT_TRUNCATED` (provider stopped at the per-call output limit), `INVALID_FINAL_OUTPUT`, `INVALID_EVIDENCE_REFERENCES`, `UNSUPPORTED_MONEY_AMOUNTS`, `UNRETRIEVED_GUIDANCE_CLAIM`, `UNSUPPORTED_NOVELTY_CLAIM` (first-time or first-ever wording beyond the retrieved window), `REQUIRED_EVIDENCE_MISSING`, `INSUFFICIENT_EVIDENCE`, `MODEL_REPORTED_INSUFFICIENT_EVIDENCE`, `NO_OUTCOME` |
| failed | `PROVIDER_DISABLED`, `PROVIDER_<KIND>` (non-transient, for example `PROVIDER_AUTH`, `PROVIDER_BAD_REQUEST`), `PROVIDER_<KIND>_RETRIES_EXHAUSTED` (timeout, rate_limited, unavailable), `PROVIDER_ERROR`, `LIVE_TOKEN_BUDGET_EXHAUSTED`, `LIVE_LEDGER_UNAVAILABLE` (the live ledger could not be reached; no request was sent), `ATTEMPTS_EXHAUSTED`, `OPERATOR_CANCELLED` (Phase 7: cancelled before it ran; `result.cancelled_by` and `note`) |

**Version compatibility.** A worker claims a job only if the job's requested versions equal the worker's own agent, prompt and tool-schema versions (older jobs: the agent and prompt named in the idempotency key). A worker built from other code never claims it: `attempts` stays unchanged, nothing is retried, and the worker logs a warning naming both version sets. The job waits until a compatible worker runs. Recording the requested versions does not change idempotency: the key and request hash are as before, so an existing job (including one an outdated worker ran) is still returned for its key.

### POST /v1/cases/{case_id}/questions

- Requires an `Idempotency-Key` header. A repeat with the same body returns 200 with the same job; a different body under the same key returns 409.
- A **new** question is refused with 503 `QUEUE_FULL` while the job queue is full (see "Job queue limits"). Repeats and 409 conflicts behave as above even then.
- Body: `{"intent": "explain_decision" | "account_activity" | "pattern_check" | "guidance", "question": "<3–300 characters>"}`. Extra fields are rejected (422).
- Each intent may use only certain tools:

  | intent | Allowed tools |
  |---|---|
  | `explain_decision` | transaction evidence, fraud patterns |
  | `account_activity` | transaction evidence, account history |
  | `pattern_check` | transaction evidence, account history, fraud patterns |
  | `guidance` | transaction evidence, guidance retrieval |

- The question is passed to the model as quoted data.

### Job queue limits (Phase 7)

Investigations and questions share one queue. A request that would create a new job is admitted only while both of these are below their limits:
- the merchant's unfinished jobs: `INVESTIGATION_QUEUE_MAX_PER_MERCHANT`, default 20;
- all merchants' unfinished jobs: `INVESTIGATION_QUEUE_MAX_TOTAL`, default 100.

"Unfinished" means status `queued` or `running`. That includes a running job whose worker lease has expired, and a queued job waiting for a compatible worker (`waiting_reason`). A slot frees when the job ends `completed`, `incomplete` or `failed`, whether finished by a worker or cancelled by an operator (`OPERATOR_CANCELLED`).

Otherwise the request gets 503 with a distinct code. `scope` is `merchant` or `total`, and `Retry-After` is `INVESTIGATION_QUEUE_RETRY_AFTER_SECONDS` (default 30), a fixed hint rather than an estimate:

```http
HTTP/1.1 503 Service Unavailable
retry-after: 30
content-type: application/json

{"detail": {"code": "QUEUE_FULL", "scope": "merchant", "message": "This merchant has 20 unfinished jobs (limit 20). Nothing was created; retry after Retry-After seconds.", "limit": 20, "unfinished": 20, "retry_after_seconds": 30}}
```

- **Nothing is written on refusal:** no job and no `investigation.requested` or `question.requested` audit record. Jobs accepted earlier are unaffected.
- **Retrying is safe:** retry the same request after `Retry-After`. For questions, use the same `Idempotency-Key`.
- **Duplicates still work when full:** a request that matches an existing job returns that job (200) even when the queue is full, and a question that reuses a key with a different body still gets 409.
- **Admission is atomic across API processes:** when several new jobs compete for the last slot, exactly one is created.
- **Not affected by a full queue:** case and job reads, transaction ingestion, dispositions and the workers.
- **Telling 503s apart:** `QUEUE_FULL` differs from the 503 for an unavailable database by its `detail.code`.

### GET /v1/cases/{case_id}/questions/{job_id}

Same shape as an investigation. `result.result` holds `answer`, `supporting_evidence[{signal, evidence_ids}]`, `evidence_references`, `missing_information` and `limitations`.

### Tools available to the agent (read-only, schema `tools-v3`)

Every tool checks that `case_id` is the job's case and belongs to the job's merchant (`CASE_OUT_OF_SCOPE`, `CASE_NOT_FOUND`), and runs in a READ ONLY transaction.

**Money in tool output (`tools-v2` and later).** Every monetary value (transaction amounts, history totals per currency, medians, rule thresholds) has three fields:
- `amount_minor`: authoritative integer minor units;
- `amount_major`: an exact string computed with Decimal and the ISO 4217 number of decimal places, for example `"1000.00"` for 100000 USD minor units;
- `currency`.

Currencies without a configured precision get no `amount_major` and a note; no precision is assumed. Decision evidence includes `reason_meanings` (amount rules apply **at or above** their threshold) and `rule_thresholds`. Thresholds are shown only when the current rules file has the same digest as the decision's `rules_digest`.

| Tool | Returns |
|---|---|
| `get_transaction_evidence` | Request, decision, model assessment and decision-time features. These are `decision_time` snapshots stored with the decision. Case status is `retrieved_now`. |
| `get_account_history` | Same account, before the case transaction by event time, window ≤ 30 days, ≤ 50 rows, retrieved now. `arrived_after_decision` flags rows that were not visible when the decision was made. |
| `inspect_fraud_patterns` | Deterministic indicators computed by code (demonstration thresholds), each with basis evidence IDs and plausible legitimate explanations |
| `retrieve_guidance` | Up to 5 chunks of the synthetic playbooks, with document/chunk IDs, versions, provenance and `untrusted_text` |

## Analyst dashboard endpoints (Phase 5)

Authenticated as above; every query is scoped by the selected merchant, and another merchant's case returns 404.

### GET /v1/whoami

For an analyst session: `{identity: "analyst", email, name, subject, issuer, memberships: [{merchant_id, role}], permissions: {role: [permission…]}, csrf_token, expires_at, idle_expires_at, now}`; 401 `NOT_SIGNED_IN` or `SESSION_EXPIRED` otherwise. For a service key: `{merchant_id, identity: "merchant API key", individual_identity: null, …}`.

### GET /v1/overview?from=&to=

Counts from stored rows only: transactions by decision; cases by status, analyst disposition and simulated action; investigation jobs by status and by provider (`investigations.by_provider`: `fake`, `live_model`, or `no_provider` when no provider ran the job, each with counts by status). No derived rates, scores or health indicators are returned.

**Time basis.** `from`/`to` (ISO timestamps, optional) filter every count on the transaction's decision time (`transactions.created_at`), including cases and investigation jobs: a job is counted by its transaction's decision time, not by when the job was requested or run. Without them the range is labelled "All time". `range.basis` states this in plain words. Investigation counts are per job; a case can have several, while the case-queue `investigation` filter uses each case's latest job.

### GET /v1/transaction-summaries?decision=&limit=20&offset=0

Recent decisions, newest first, with amount (minor units, derived major units, currency), account, category, `decision`, `simulated_action`, `reason_codes`, `rules_version`, `model_status` and `fraud_probability` (null when not scored, never 0), and `case_id`/`case_status`. `case_id` is null for allowed transactions and until the asynchronous case consumer has created the case. `decision` filters on `allow | review | block`. `X-Total-Count` holds the total. `GET /v1/transactions` is unchanged and still returns the stored decisions.

### GET /v1/cases/{case_id}/evidence

Uses the same read-only tool functions as the agent: `transaction` (decision-time snapshot), `history` (account history **retrieved now**, each row marked with whether it arrived after the decision) and `patterns` (heuristic indicators). Runs in a READ ONLY transaction.

### GET /v1/cases/{case_id}/history

The audit records of the case's transaction, oldest first (decision, investigation and disposition events).

### GET /v1/cases/{case_id}/investigations and /questions

The case's jobs of that kind, newest first (at most 20), in the same shape as the single-job endpoints.

### GET /v1/cases/{case_id}/jobs/{job_id}/evidence

The evidence items the run's tools returned, keyed by evidence ID, stored when the job finished: `{recorded, items, note}`. Jobs that finished before migration 006 have `recorded: false` and an explanatory note.

### POST /v1/cases/{case_id}/disposition

Body: `{"action": "confirm_fraud" | "false_positive" | "escalate" | "close", "expected_version": <int>, "note": <optional, ≤ 500 chars>}`. Unknown fields are rejected.

| Action | Allowed from | Effect |
|---|---|---|
| `confirm_fraud` | open, in_review, escalated | label `confirmed_fraud`; an open case moves to `in_review` |
| `false_positive` | open, in_review, escalated | label `legitimate`; an open case moves to `in_review` |
| `escalate` | open, in_review | status `escalated`; label unchanged |
| `close` | open, in_review, escalated | status `closed`, `closed_at` set; label unchanged (a case can be closed unlabeled) |

A closed case accepts no further actions. Closure and the fraud label are independent. Payment decisions and simulated actions never change.

- **Optimistic concurrency.** `expected_version` must equal the case's current `version`; the row is locked, and a successful change increments it. Otherwise 409 `{"code": "VERSION_CONFLICT", "message", "current_version"}` and nothing is written: no request silently overwrites another.
- A disallowed transition returns 409 `{"code": "TRANSITION_NOT_ALLOWED", "message"}`. Another merchant's case returns 404.
- **Atomic.** The case update, an audit record (`case.disposition_changed`) and an outbox event are written in one transaction. Requires an analyst session with role `analyst` (merchant keys get 403 since Phase 7). `disposition_by` is `analyst:<email>` for label changes; the audit actor and the feedback event's `actor` are `{type: "analyst", merchant_id, role, issuer, subject, email, individual_identity: email}`. Changes made before Phase 7 keep `merchant:<merchant_id>` and `{type: "merchant_api_key", …, individual_identity: null}`.
- Returns the updated case.

## Request limits (Phase 7)

**Body size: every route.** A request body larger than `MAX_REQUEST_BODY_BYTES` (default 65,536) gets 413. That happens before routing, authentication, the rate limit or any database access, so nothing is written.
- A declared `Content-Length` over the limit is refused without reading the body.
- A chunked or streamed body is read only until it passes the limit. The server does not wait for the rest of the stream.
- The response closes the connection.

```http
HTTP/1.1 413 Request Entity Too Large
content-type: application/json
connection: close

{"detail": {"code": "REQUEST_TOO_LARGE", "message": "Request body exceeds 65536 bytes", "max_bytes": 65536}}
```

**Rate: per authenticated merchant.** On every `/v1` route except `/v1/whoami`, a merchant gets at most `RATE_LIMIT_REQUESTS` requests (default 1,200) per fixed window of `RATE_LIMIT_WINDOW_SECONDS` (default 60). Further requests in that window get 429 with `Retry-After`: the whole seconds until the window ends.
- **One merchant, one budget.** The limit is shared by the merchant's API key and all its signed-in analysts, across every API process.
- **Other merchants are unaffected.**
- **What counts:** a request counts after authentication succeeds and before payload validation. Malformed and replayed requests count; unauthenticated (401) requests do not.
- **Rejected requests still count.** A client that ignores `Retry-After` stays limited until the window ends.
- **A 429 does nothing else:** no decision, case change or job is created. Retry the same request with the same `Idempotency-Key` after `Retry-After`: a first submission is processed normally, and a repeat replays as before.

```http
HTTP/1.1 429 Too Many Requests
retry-after: 30
content-type: application/json

{"detail": {"code": "RATE_LIMITED", "message": "More than 1200 requests in 60 s for this merchant", "limit": 1200, "window_seconds": 60, "retry_after_seconds": 30}}
```

The limits do not apply to `/health/*`, `/auth/*` (no merchant yet) or `/v1/whoami` (an analyst may not have chosen a merchant). If the rate counter cannot be updated, a limited route returns 503, like any other database failure on these routes.

## GET /health/live, /health/ready and /health/model

Liveness checks the API process. Readiness checks the database schema is reachable.

`GET /health/model` (Phase 7) reports the scoring model this API process serves. It needs no authentication and contains no secrets:

```json
{"status": "loaded", "reason": null, "model_version": "fraud-txn-features-v1-61b6f9ff0483", "identity_sha256": "61b6…",
 "feature_schema_version": "txn-features-v1", "fraud_review_threshold": 0.0325, "anomaly_review_threshold": 0.5096,
 "anomaly_policy": "shadow", "feature_source": "postgres", "bundle_directory": "fraud-txn-features-v1-61b6f9ff0483"}
```

Without a bundle it reports `{"status": "unavailable", "reason": "MODEL_NOT_CONFIGURED", "model_version": null, …}`; after a failed load, `"reason": "MODEL_LOAD_FAILED"`. Used by `scripts/model_promote.sh` to verify a promotion or rollback (docs/OPERATIONS.md).

`candidate` is `null` unless a shadow candidate is configured (`MODEL_CANDIDATE_BUNDLE_PATH`). Then it is `{"status": "loaded", "model_version", "identity_sha256", "fraud_review_threshold", "bundle_directory", "counts": {"scored", "error", "invalid_features", "not_scored", "unavailable"}, "last_error"}`, or `{"status": "unavailable", "reason": "CANDIDATE_LOAD_FAILED", "error", …}`. Counts are per API process. The candidate never appears in transaction responses: decisions, replays and `GET /v1/transactions/{id}` are unchanged. Its per-transaction record is stored separately (docs/OPERATIONS.md, "Evaluating a candidate in shadow").

## Pending event contract

Events written since API 0.2.0 have `schema_version` 2. Events already stored with `schema_version` 1 are kept as written.

Version 1 contains event_id, schema_version, event_type, merchant_id, account_id, transaction, and decision.

Version 2 contains the same fields, plus `decision.model_assessment` and `model_features`. `model_features` holds the txn-features-v1 numeric values used for scoring, or null when not scored. These values appear in events (for audit and skew monitoring) but not in API responses.

Since Phase 3, version-2 events also carry an optional `shadow_features` object, which is null unless FEATURE_SHADOW_SOURCE is set: `{source, status (fresh | stale | invalid | unavailable), fallback_reason, feature_as_of, values}`. It is never used for the decision. The field is additive; consumers that ignore unknown fields are unaffected.

Kafka delivery (topic `risklens.transaction-decided`, key `[merchant_id, account_id]`, headers `event_id`, `schema_version`, `event_type`) is at least once. The same event can arrive more than once, and one account's events arrive in publish order, not event-time order. Consumers must deduplicate by event_id.

Consumers must branch on schema_version. 

**Case feedback events (Phase 5).** `case.disposition_changed` (schema_version 1) is published to the separate topic `risklens.case-feedback` with the same key and headers. Payload: `event_id`, `schema_version`, `event_type`, `merchant_id`, `account_id`, `case_id`, `transaction_id`, `action`, `note`, `previous` and `current` (`case_status`, `analyst_disposition`, `version`) and `actor`. No consumer reads this topic yet; it is the feedback input for later evaluation work.

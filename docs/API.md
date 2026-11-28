# API contract

Every `/v1` endpoint requires `X-API-Key`. The server derives the merchant from the key. Client-supplied merchant IDs are not accepted.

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

2500 USD minor units represents $25.00. First submission returns 201. A matching retry returns 200 with `Idempotency-Replayed: true`. Changed payload or duplicate external ID under a new key returns 409. Invalid credentials return 401; malformed data returns 422; database availability failures return 503. Retry a 503 with the same payload and key.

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
| `stale_features` | The event is more than MODEL_FEATURE_MAX_LAG_SECONDS ahead of the feature snapshot, so recent history may be missing | `FEATURE_SNAPSHOT_BEHIND_EVENT` |
| `invalid_features` | The transaction or its history is outside the feature contract | `CURRENCY_NOT_IN_FEATURE_CONTRACT`, `CATEGORY_NOT_IN_TRAINING_VOCABULARY`, `HISTORY_LIMIT_EXCEEDED`, `HISTORY_ROW_INVALID`, `NON_FINITE_FEATURE` |

`fraud_probability` and `anomaly_score` are `null` whenever they were not computed; they are never reported as zero. `anomaly_score` can also be null on a scored assessment if only the Isolation Forest failed. It is an anomaly score (higher is more unusual), not a probability. `fraud_probability` is an uncalibrated XGBoost score; `fraud_review_threshold` is the cut-off used. `model_version` and `feature_schema_version` are present whenever a bundle is loaded. `feature_as_of` is the time of the history snapshot.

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

## GET /health/live and /health/ready

Liveness checks the API process. Readiness checks the database schema is reachable.

## Pending event contract

Events written since API 0.2.0 have `schema_version` 2. Events already stored with `schema_version` 1 are kept as written.

Version 1 contains event_id, schema_version, event_type, merchant_id, account_id, transaction, and decision.

Version 2 contains the same fields, plus `decision.model_assessment` and `model_features`. `model_features` holds the txn-features-v1 numeric values used for scoring, or null when not scored. These values appear in events (for audit and skew monitoring) but not in API responses.

Consumers must branch on schema_version. Partition future Kafka events using merchant_id plus account_id. Use event_id for deduplication. No publisher runs in Phase 1.

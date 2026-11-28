# Streaming and behavioral features

Add Kafka, Redis, and reliable case creation.

1. Add Kafka and Redis to a Compose profile with health checks and configurable endpoints.

2. Publish committed outbox events with acknowledgement and retry. Use event_id and account partition keys; document at-least-once delivery.

3. Deduplicate feature updates and case creation. Implement count/spend velocity with explicit event-time, late-event, and out-of-order policies.

4. Store feature version, as-of time and freshness in Redis. Test normal replay and stale/missing feature fallback.

5. Create review cases for suspicious outcomes using idempotent consumers. Keep simulated action state separate from analyst disposition.

6. Kill/restart publishers and consumers and verify no lost decisions or duplicate cases. Measure lag.

7. Implement optional Plaid adapter only after simulator replay works. Handle modified/removed transactions and persisted sync cursors.

## Feature consistency requirements (carried over from Phase 2)

- Keep the txn-features-v1 definitions: same merchant and account, whole-second resolution, windows `[t − w, t)`, same-second exclusion, 30-day maximum history, no labels.
- Distinguish event-time history from what is applied and visible when scoring starts. Report feature_as_of and the aggregate's applied watermark with every scored decision. Treat a watermark behind the event beyond the configured lag as `stale_features`, never as zero activity.
- Document behavior for concurrent same-account requests, late and out-of-order events, and duplicates (deduplicate by event_id). Velocity can undercount under these conditions; do not claim strict velocity enforcement unless per-account serialization is implemented and tested.
- If per-account ordering is added (for example partitioning by merchant_id plus account_id), test it under concurrency and state exactly what it guarantees, and what it does not.
- Prove parity: replayed events must give the same feature values from Redis as offline computation and as the PostgreSQL path (scripts/replay_dataset.py provides the baseline). Report any mismatch.

Finish by updating docs/STATUS.md with evidence and remaining limitations.

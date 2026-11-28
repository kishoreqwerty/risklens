# Reliability and release

Prepare an operationally credible demo release.

1. Add PostgreSQL connection pooling, bounded worker concurrency, API rate limiting, request size limits, and backpressure.

2. Test restart/replay behavior and feedback write conflicts.

3. Run sustained load with published workload and hardware details. Measure p50/p95/p99 and client dispatch lateness.

4. Complete authentication, secret handling, dependency scans, CI integration tests, and backup/restore verification.

5. Create a model promotion/rollback procedure and use shadow scoring to evaluate changes.

6. Finish a runbook, limitations section, and demo script with observed results.

Finish by updating docs/STATUS.md with evidence and remaining limitations.

# Foundation

Run the included API and database, inspect the persisted records, and understand retry semantics.

1. Run setup, migrations, readiness, and the simulator using README.md.

2. Run all PostgreSQL integration tests. Verify concurrent duplicate submissions produce one transaction, one audit record, and one pending event.

3. Use Swagger to retry a request and to try a second merchant key. Observe 200 replay, 409 conflict, and 404 cross-merchant access.

4. Review rules.json. Confirm the supplied thresholds are demonstration settings and that amount_minor is an integer.

5. Record local platform, dependency versions, test output, and limitations in STATUS.md.

Finish by updating docs/STATUS.md with evidence and remaining limitations.

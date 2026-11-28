# AWS demo deployment

Deploy the verified application briefly and record a reproducible demo.

1. Choose instance size from measured local CPU/RAM needs. Estimate total cost and verify credit eligibility first.

2. Create infrastructure configuration with resource tags, private database access, TLS and least-privilege credentials.

3. Use hosted OpenAI inference. Model provider keys belong in backend secret storage.

4. Deploy, migrate explicitly, seed synthetic data, run smoke tests, and record the analyst workflow.

5. Capture actual latency, resource use, and spend. Never describe a short demo as an established production deployment.

6. Tear down and inspect residual disks, IP addresses, snapshots and logs. Document the cleanup.

7. Only then consider Flink, multiple VMs, self-hosted GPU inference or specialized parallel agents.

Finish by updating docs/STATUS.md with evidence and remaining limitations.

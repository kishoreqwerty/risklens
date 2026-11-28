# Agent quality and observability

Measure quality, cost, and failure recovery.

1. Build a versioned hand-reviewed benchmark with expected evidence, tool needs and legitimate alternatives.

2. Implement metrics in EVALUATION.md and retain held-out cases.

3. Compare fixed evidence-plus-summary baseline against ReAct on quality, latency, calls and cost.

4. Add Prometheus metrics and traces with bounded-cardinality labels. Never put account IDs, secrets, or full prompts in metric labels.

5. Inject provider timeouts, malformed outputs and unsupported citations. Report all incomplete/failed cases in denominators.

6. Publish reproducible results and representative failure analyses. Add hybrid retrieval/reranking only if evaluation justifies it.

Finish by updating docs/STATUS.md with evidence and remaining limitations.

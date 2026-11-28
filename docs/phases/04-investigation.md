# ReAct investigation and RAG

Build one tool-using investigation agent with bounded execution.

1. Implement the four tenant-scoped read-only tools in AGENT_DESIGN.md and test their authorization independently.

2. Create licensed/public or synthetic playbook documents with provenance. Ingest into pgvector and evaluate retrieval.

3. Add configurable OpenAI provider and a fake provider for tests. Add tool selection, tool execution, observation, repeat, and termination nodes in LangGraph.

4. Persist workflow checkpoints and deduplicate case runs. Set maximum tool rounds, token budget, timeout, and retry policy.

5. Validate structured summaries and evidence IDs. Preserve incomplete outcomes for review. Capture tool actions and token usage.

6. Add analyst case questions through a bounded intent schema and authorized tool routing.

7. Use synthetic data for initial live calls and require a small explicit live-test budget. Verify scoring continues while the provider is unavailable.

Finish by updating docs/STATUS.md with evidence and remaining limitations.

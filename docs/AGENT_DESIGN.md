# Investigation agent design

## Initial agent

One LangGraph-managed agent uses a ReAct-style loop. The OpenAI model selects read-only tools, sees their results, and either requests another tool or produces a structured summary. A fixed retrieval-plus-summary chain is not sufficient to demonstrate agent-selected tool use.

## Tools

- get_transaction_evidence(case_id) returns the decision, rule/model versions, features, and evidence IDs.
- get_account_history(case_id, window) returns bounded prior activity for the authorized account.
- inspect_fraud_patterns(case_id) returns computed indicators and plausible legitimate explanations supported by available evidence.
- retrieve_guidance(case_id, query) returns relevant playbook chunks with document/chunk IDs and provenance.

Derive merchant context from trusted workflow state. Tools must reject IDs outside that merchant even when requested by the model. Treat transaction descriptions and retrieved text as untrusted data. Do not expose arbitrary SQL, filesystem access, unrestricted URLs, payment actions, or credential tools.

## State and execution

Persist case_id, merchant_id, transaction_id, evidence results, tool-call count, run version, status, and final output. Use durable checkpoints and an investigation-job deduplication key. Configure timeouts, max rounds, max tool calls, token budget, and concurrency in settings. Retries must be bounded and distinguish transient failures from invalid input.

Record concise action summaries, tool names, durations, evidence IDs, token usage, provider request IDs where available, and errors. Do not require storing hidden model reasoning.

## Output and validation

A schema should include case_id, summary, evidence_references, observed_signals, alternative_explanations, recommended_checks, and limitations. Validate schema and references against tool-returned evidence. Deterministic reference validation proves an ID exists; it does not prove a claim is supported. Use labeled evaluation and human review to assess factual support.

On insufficient evidence or exhausted limits, mark the case incomplete with a reason and expose it for analyst review. The agent cannot override the fast payment decision or perform real financial actions.

## Retrieval

Start with curated public or clearly marked synthetic investigation playbooks and PostgreSQL/pgvector. Version document ingestion, chunking, and embedding model. Rebuild or migrate the index when changing embedding models. Evaluate retrieval before adding hybrid search, reranking, MMR, or source weighting.

## Provider and cost

Use backend-only OpenAI credentials. Configure model IDs through the environment. Add a fake provider for offline tests, and run live integration tests only when explicitly enabled with a budget. Track total input/output tokens, calls, retries, and cost per investigation. Model limits and current provider pricing must be checked when implementing Phase 4.

## Extensions

Separate transaction, history, pattern, and guidance agents only after the one-agent baseline works. Reuse tool contracts and compare quality, latency, and cost. MCP can expose reusable tools later. Self-hosted inference is an optional provider implementation.

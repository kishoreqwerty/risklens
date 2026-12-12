# Delivery roadmap

| Phase | Deliverable | Completion evidence |
|---|---|---|
| 1 | Transaction API, rules, persistence, idempotency, outbox records | API smoke test and PostgreSQL integration suite |
| 2 | Data contract, XGBoost and Isolation Forest | Reproducible temporal evaluation and compatible serving features |
| 3 | Kafka publisher, Redis features, review cases | Crash/replay, duplicate delivery, lag and feature correctness checks |
| 4 | One ReAct-style LangGraph investigation agent and RAG | Tool loop, tenant isolation, evidence validation, bounded failures |
| 5 | React analyst dashboard and feedback | Real API data, role checks, optimistic concurrency and end-to-end case review |
| 6 | Agent/model evaluation and operational metrics | Versioned benchmark report, failure recovery and cost accounting |
| 7 | API resilience and release hardening | Load tests, pool sizing, rate limits, CI, recovery runbook |
| 8 | Short-lived AWS demo | Repeatable deploy, observed cost, successful teardown |

Complete one phase at a time. Record what works, remaining limitations, exact test commands, and observed measurements in STATUS.md. Avoid resume numbers until experiments support them.

Phases 1–5 are implemented and verified locally. Phase 6 is at a checkpoint: its evaluation framework, fixed baseline, tracing, monitoring and accounting protections are verified offline; live evidence is limited to one completed baseline run and one ReAct run stopped by the budget, with no comparable live pair (docs/STATUS.md). The analyst accounts and role checks from the Phase 5 deliverable were delivered in Phase 7. Phase 7 is in progress (docs/STATUS.md lists what is done and what remains); Phase 8 is an implementation specification. The finished target has one investigation agent that uses multiple tools. Splitting it into specialized agents is an optional measured extension.

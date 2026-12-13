# Evaluation plan

## Fraud models

Report precision, recall, F1, PR-AUC, review rate, and false positives per 1,000 legitimate transactions. Compare rules, XGBoost, Isolation Forest signals, and the combined decision policy. Publish split dates, class prevalence, label assumptions, threshold selection, and feature availability.

## Investigation quality

Create an initial hand-reviewed benchmark of case questions and expected evidence. Keep cases used to tune prompts separate from held-out evaluation. Measure retrieval recall@k, evidence coverage, claim support, tool-selection correctness, case completion, and appropriate abstention. Define each denominator.

Completion rate = validated completed investigations / all eligible submitted investigations. Also report failed, timed-out, incomplete, and still-running cases. Do not silently exclude failures. RAGAs/DeepEval are optional evaluation helpers; document judge model, rubric, disagreements, and cost if used.

## Reliability experiments

- Concurrent identical requests create one transaction, audit record, and event.
- Payload/key conflicts return 409.
- Tenant isolation applies to API, tools, retrieval, and dashboard.
- Crash publisher after acknowledgement but before marking published; consumers deduplicate.
- Stop workers, accumulate backlog, restart, and measure recovery.
- Inject LLM timeouts, rate limits, malformed JSON, unknown evidence IDs, and adversarial retrieved text.

## Performance

Record hardware, software versions, input distribution, duration, concurrency, and warm-up. Measure p50/p95/p99 decision latency, throughput, error rate, Kafka lag, feature freshness, investigation latency, and LLM cost. Use bounded open-loop load with dispatch delay accounting so client saturation cannot masquerade as server performance.

Start with 10,000 replayed transactions and a documented suspicious-case proportion as an experiment target. Increase only after correctness and resource observations support it. This is a planned corpus size, not an achieved result.

Use comparable baselines for before/after claims. Keep raw run metadata and generated reports under artifacts/; publish selected sanitized results intentionally.

## Phase 6: investigation evaluation (implemented)

Held-out set `eval-v1` in `evaluation/` (data card: `evaluation/README.md`): 13 synthetic scenarios (suspicious activity, legitimate unusual purchases, missing and contradictory evidence, JPY/KWD currency precision, late history, guidance questions incl. one with no relevant guidance, instruction injection in the question and in stored merchant data) and 24 retrieval queries in paraphrase groups, 5 with no relevant guidance. Each scenario lists required tools and evidence, expected indicator states, acceptable statuses and outcomes (often several), required result sections and unsupported claims to avoid. It was written after prompts, tools and corpus were fixed and is kept apart from the development examples in `tests/` and `rag/eval_queries.json`.

Run (offline, fake provider; writes `artifacts/evaluation/<timestamp>-fake/report.{json,md}`):

```sh
./scripts/run_evaluation.sh                       # workflow, retrieval and answers
./scripts/run_evaluation.sh --layers retrieval
```

Layers and denominators:
- **Workflow:** every submitted scenario counts (completed, incomplete, failed and harness errors). Checks: required tools used, required evidence retrieved, indicator states (incl. "not evaluated" when inputs are missing), late rows marked, guidance retrieved, case unchanged under injection. Plus a failure-injection suite: provider timeouts, malformed output, invalid final JSON, unsupported citations, live budget exhaustion before a call, unreachable ledger (fail closed), tenant isolation, incompatible worker. Completion rate = status completed with outcome complete / all submitted.
- **Retrieval:** recall@1, recall@3 and MRR@5 over queries with relevant guidance; per paraphrase group; top scores of no-relevant queries (the retriever has no threshold). The Phase 4 development set is reported alongside, labelled as not held-out.
- **Answers:** deterministic proxies (`evaluation/checks.py`, versioned: reports record `checks_version`; `checks-v2` adds context-aware handling of the unstored-data check, where a missing item counts as an answer omission only if the model's context contained it and is otherwise "not applicable: context not provided", and a check that an unavailable item such as a missing model score is listed as missing evidence, not conflicting evidence; `python -m evaluation.reevaluate <run dir>` re-applies the current answer checks to saved snapshots without modifying them. `checks-v2` was revised after, and informed by, the 2026-12-01 live result, so its re-application to that run is diagnostic, not a fresh held-out measurement; `checks-v1` results are kept as recorded): citations resolve to the run's evidence, money matches evidence amounts, exact amount_major for JPY/KWD, no unsupported claims (global and per scenario, negation-aware), acceptable outcome, required sections. No LLM judge.

**Fake-provider results demonstrate workflow behaviour only.** The fake provider is a fixed script; its answers are not language-model output and say nothing about model quality. The real-model runner is opt-in (`--provider openai`) and refuses to run unless `RUN_LIVE_EVAL=1`, `OPENAI_LIVE_ENABLED=true`, a positive budget and `LIVE_LEDGER_DATABASE_URL` are set; it was run once, on 2026-12-01, as the frozen one-scenario comparison (below).

Results (2026-11-29/30, fake provider, hash index `feature-hash-v1:384:headings-v1`): see docs/STATUS.md ("Phase 6 results").

### Baseline vs ReAct

`--layers comparison` runs both strategies on the same case, built once per scenario from the same data: the fixed evidence-plus-summary baseline (`investigation_strategy=baseline`: a predetermined tool plan runs first, then the model may only call `submit_findings`, one request plus bounded repairs) and the ReAct agent (the model selects tools). Both use the same provider adapter, tools and tenant checks, tool-result cap, token caps, live ledger and output validation; the report lists the differences in evidence access and budgets. Metrics: completion, required-evidence coverage, evidence items, model-directed vs fixed tool calls, provider calls, repairs, input/output tokens, elapsed and wall time. Every submitted run counts.

Every run's diagnostics (action log with exact tool arguments, validation failures with rejected outputs, repairs, retries, finish reasons, per-call usage, ledger calls) are exported to `diagnostics/` before cleanup; a failed export keeps the run's rows. Each run gets an outcome class: `completed`, `insufficient_evidence`, `model_output_rejected`, `execution_limit` (rounds, time or token caps: a result of the strategy under its limits), `provider_or_infrastructure_failure` or `stopped_by_live_budget_or_ledger`. A pair containing either of the last two is **not comparable**: it is listed separately and excluded from the comparative metrics, so a budget-truncated pair is never treated as a completed comparison. Evidence snapshots, results, usage and ledger calls of every run are written to `snapshots/` in the report directory.

With the fake or scripted providers these runs **verify the comparison machinery only**; they say nothing about which strategy produces better real-model answers. `--layers reservations` sizes a live comparison: the fake provider is accounted as if live against isolated test ledgers, giving per-call reservations and the peak need per run (a lower estimate: live outputs are longer).

### Retrieval report

recall@k = hits at k / queries that list at least one relevant document, where a hit means one of the first k retrieved chunks belongs to a relevant document; MRR@5 averages 1/rank over the same queries. Queries without relevant guidance are excluded from recall and MRR and reported in their own table with the document and score returned. The report lists every held-out query with its relevant documents, the documents of its top three chunks and the rank. The development set (`rag/eval_queries.json`) is reported separately and labelled not held-out. The held-out set `retrieval-eval-v1` has not been used for tuning; if its results guide a change, it becomes development data and final results need a fresh set (`retrieval-eval-v2`). Hybrid retrieval and reranking are deliberately not added yet.

### Live evaluation (one run, 2026-12-01; not comparable)

The live comparison is frozen in `evaluation/live_comparison_v1.json` and planned offline with `./scripts/live_plan.sh plan`; `docker compose --profile live-test run --rm live-evaluation` runs it only if everything still matches the manifest (docs/OPERATIONS.md). One authorized run (2026-12-01, manifest `live_comparison_v1`): the baseline completed after two repairs and ReAct was stopped by the budget before its fourth request, so the pair is not comparable and no completed live ReAct investigation exists (docs/STATUS.md). Not yet done: a comparable live evaluation. `live_comparison_v2` (the same scenario, as a repeatability check rather than a fresh benchmark; from v2 on, the code it executes and `checks-v2` are also pinned) is frozen and planned offline. It ran once on 2026-12-13 with cap 166,548 (authorized). Both strategies completed and the pair was comparable; 45,854 tokens were charged, about $0.055. This was a repeatability check of an already-examined scenario, not a fresh benchmark (docs/STATUS.md).

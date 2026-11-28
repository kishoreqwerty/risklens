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

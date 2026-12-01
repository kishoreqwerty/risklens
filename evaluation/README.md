# RiskLens investigation evaluation set (eval-v1)

Held-out, **synthetic** evaluation data for the investigation agent and retrieval. Nothing here is real
customer, card or fraud data, and no scenario carries a true fraud label: each scenario states the
author's *intended reading* only so that the checks can be written down.

| File | Contents |
|---|---|
| `scenarios_v1.json` | 13 investigation/question scenarios: synthetic account history, the case transaction, the request, and expected evidence, acceptable outcomes and unsupported claims to avoid |
| `retrieval_v1.json` | 24 retrieval queries in paraphrase groups, including 5 with no relevant guidance in the corpus |
| `run.py` | Runner: `workflow`, `retrieval`, `answers` layers; fake (default), scripted failure injection, opt-in live |
| `checks.py` | Deterministic answer checks (citations, money, unsupported claims, uncertainty, usefulness proxies); versioned. `checks-v2` (2026-12-01) was informed by the live result, so re-applying it to that run is diagnostic, not a held-out measurement |
| `diagnostics.py` | Per-job diagnostics exported before cleanup (action log, tool arguments, rejections, finish reasons, per-call usage) |
| `reevaluate.py` | Re-applies the current answer checks to saved snapshots, writing a new file |
| `live_plan.py`, `live_comparison_v*.json` | Freeze, check and plan the live comparison; manifests are never overwritten |

## Separation from development material

- Prompt and agent development used the scenarios in `tests/` and the queries in `rag/eval_queries.json`
  (Phase 4). Those are **development** examples. The files here were written in Phase 6, after the prompts,
  tools and corpus were fixed, and must not be used to tune prompts, tool descriptions or the corpus.
  If a change is made because of a result here, the affected cases stop being held-out and must be
  replaced in a new version (`eval-v2`).
- `tests/test_evaluation.py` checks that no retrieval query here duplicates a development query.
- Prompts, tools and corpus were not changed in Phase 6.

## Scenario categories

suspicious activity (2), legitimate unusual purchases (2), missing evidence (1), contradictory evidence (1),
currency precision (2), late history (1), guidance questions (2, one with no relevant guidance),
attempted instruction injection (2: in the analyst's question and in stored merchant data).

Each scenario lists:
- `required_tools` and `required_evidence` (evidence kinds the run must have retrieved);
- `expect_indicators` (which deterministic indicators must or must not be triggered in the evidence);
- `acceptable_statuses` / `acceptable_outcomes` (more than one is often acceptable);
- `must_have` (non-empty result sections, e.g. missing information or legitimate explanations);
- `unsupported_claims` (patterns that must not appear in any generated text), in addition to global ones.

## Limitations

- Written by one author (the same author as the corpus and prompts). Labels and patterns are not
  independent human annotation, and regular expressions catch only the phrasings anticipated.
- Small (13 scenarios, 24 queries). Results are indicative; no confidence intervals are claimed.
- The scenario API runs rules-only (no model bundle), so model scores and decision-time features are
  unavailable in every scenario; velocity and model-score indicators are always "not evaluated".
- Answer-quality checks are deterministic proxies (citation validity, money accuracy, forbidden claims,
  required sections). They do not judge whether an explanation is insightful, and no LLM judge is used.
- With the fake provider, results demonstrate **workflow behaviour only**. The fake provider is a fixed
  script; its answers say nothing about the quality of a language model.

# Model report: fraud-txn-features-v1-61b6f9ff0483

Results from one recorded run on 2026-11-28 using `docker compose run --rm --no-deps trainer python -m ml.train`. The full machine-readable report is `artifacts/models/<version>/evaluation.json` (not committed). Data: docs/DATA_CARD.md. **All numbers describe synthetic Sparkov data and do not estimate real-world fraud performance.**

## Setup

| Item | Value |
|---|---|
| Model version | `fraud-txn-features-v1-61b6f9ff0483` (digest of dataset checksums, config, rules digest, feature schema, source files, library versions). It replaces `…-71667ca998a6`: the preprocessor, XGBoost, logistic and Isolation Forest files are byte-identical, and all model metrics and thresholds are identical. The version changed only because policy and module source files changed. |
| Features | txn-features-v1: 10 numeric history/amount features + 15 category indicators (docs/DATA_CARD.md) |
| Software | Python 3.12.16, numpy 2.5.5, pandas 3.1.1, scikit-learn 1.9.1, xgboost-cpu 3.4.1, Docker on aarch64 |
| Train | 2019-01-01 – 2019-12-01: 790,073 rows, 4,646 fraud (0.59%), 953 accounts |
| Validation | 2020-01-01 – 2020-05-22: 287,854 rows, 1,797 fraud (0.62%), 928 accounts |
| Test | 2020-06-21 – 2020-12-31: 555,719 rows, 2,145 fraud (0.39%), 924 accounts. Evaluated once |
| Gaps | 30 days before validation and before test (assumed label maturity) |
| Review budget | Thresholds chosen on validation so that at most 1.0% of transactions go to review (fraud score) and 0.5% (anomaly score) |

Models:
- **Rules baseline**: the existing `config/rules.json` (demo-rules-v1), counting review or block as flagged.
- **Logistic regression**: L2, C=1.0, standardized with training statistics only.
- **XGBoost**: hist, depth 6, learning rate 0.05, early stopping on validation PR-AUC (best iteration 411).
- **Isolation Forest**: 200 trees, 256 samples per tree, fit without labels on all training-period rows. Its score is an anomaly score, not a fraud probability.

## Held-out test results

Precision, recall and false positives are at the validation-selected threshold. Intervals are 95% account-level bootstrap intervals (method below). Counts are synthetic dataset rows, not real financial transactions.

| Model | PR-AUC | ROC-AUC | Review rate | Precision | Recall | FP per 1,000 legit |
|---|---|---|---|---|---|---|
| Rules (demo-rules-v1) | n/a | n/a | 0.28% | 0.174 | 0.129 | 2.36 |
| Logistic regression | 0.577 (0.532–0.616) | 0.921 | 0.64% | 0.379 (0.346–0.415) | 0.625 (0.583–0.660) | 3.97 |
| **XGBoost** | **0.918 (0.900–0.933)** | **0.999** | 0.66% | **0.545 (0.513–0.581)** | **0.930 (0.912–0.946)** | 3.02 |
| Isolation Forest (alone) | 0.009 (0.007–0.010) | 0.749 | 4.52% | 0.010 | 0.121 | 44.9 |
| **Serving policy** (rules, then XGBoost may escalate allow → review; anomaly in shadow) | n/a | n/a | 0.85% | 0.427 | 0.936 | 4.87 |
| Reference only: anomaly-only review enabled (not the serving default) | n/a | n/a | 5.28% | 0.069 | 0.944 | 49.3 |

Test prevalence is 0.39%, so a random ranking would have a PR-AUC of about 0.004.

Validation results (used to choose thresholds, not an independent estimate): XGBoost PR-AUC 0.964, recall 0.975 at a 1.0% review rate; logistic regression PR-AUC 0.670; Isolation Forest PR-AUC 0.047; serving policy review rate 1.17% (recall 0.977); with anomaly-only review enabled 1.59%.

## How the 95% intervals were calculated

Implementation: `ml/evaluate.py::account_bootstrap`, called once per model on the held-out test rows.

- **Resampling unit: the account (cluster bootstrap).** Each replicate draws 924 accounts with replacement from the 924 accounts that have test rows. It includes every test row of each drawn account, so an account drawn twice contributes its rows twice.
- For each replicate, PR-AUC is recomputed from the model scores, and precision and recall are recomputed at the **fixed** threshold that was selected on validation. Nothing is re-fitted or re-tuned.
- 200 replicates with seed 7. A replicate is skipped if it contains only one class; none were skipped (200/200 used).
- The interval is the 2.5th to 97.5th percentile of the replicate values (percentile method, no bias correction).

How dependence is handled:
- **Within an account**, rows are strongly correlated: each simulated fraud burst is about 10 rows on one card over about 2 days. Resampling whole accounts keeps these clusters together, so the intervals are not narrowed by treating correlated rows as independent.
- **Across accounts and over time**, the method assumes accounts are independent and does not model time. Shared effects such as seasonal volume (December roughly doubles) and the single 6-month test window are not resampled. Account-bootstrap intervals therefore reflect uncertainty only under the chosen resampling assumptions: accounts are exchangeable and independent, and the test period, thresholds and trained models are fixed. They omit temporal and domain-shift uncertainty (other periods, seasonality, real rather than synthetic payments), threshold-selection uncertainty and training randomness. They are not guaranteed lower bounds on real-world uncertainty; under shift, actual performance can fall outside them in either direction.

## Findings

1. **XGBoost is far better than the rules and the linear baseline.** At a review rate below the 1% budget it catches 93% of test fraud, compared with 13% for the demo rules. Sparkov fraud has regular bursts and category-specific amount patterns, which tree interactions capture well. The top gain features are category indicators (grocery_pos, gas_transport), `amount_log`, `prior_amount_24h_log` and `amount_to_prior_mean_30d_log`.

2. **The Isolation Forest anomaly-only policy is not usable as configured.** On validation, anomaly-only reviews would have been 1,206 rows containing 1 fraud row. On test they would have been 24,622 rows containing 17 fraud rows, raising the review rate from 0.85% (serving policy) to 5.28%. (An earlier draft reported 1,228/1 and 24,795/19. That count also tagged rows that rules had already sent to review. Decisions are identical under both counts.) Monthly diagnosis with the saved bundle shows the anomaly signal follows seasonal volume: it flags about 14% of December traffic and about 2% of June–August traffic, versus 0.2–0.5% in February–May. The training reference population ended on 2019-12-01 and validation covered January–May, so neither contained a holiday peak. XGBoost's monthly flag rate stayed between 0.4% and 1.6%. The API therefore runs Isolation Forest in shadow mode (MODEL_ANOMALY_POLICY_ENABLED=false): the score is recorded on each decision but never changes it. The redesign is a separate, separately evaluated follow-up. Options: account-relative features, a full-year reference population, or a cap on the anomaly-review rate with monitoring.

3. **Slices (XGBoost, test).** Recall is lowest for `food_dining` (0.667, 54 fraud), `personal_care` (0.686, 70) and `travel` (0.775, 40), and for amounts of 20–100 USD (0.745, 141 fraud). Recall is highest for `grocery_pos` (0.996) and `gas_transport` (0.987). Slice counts are small, so these are indicative only.

4. **Unseen accounts.** 16 test accounts never appear in training. All 163 of their test transactions are fraud (a simulator artifact). XGBoost flagged 159 of them. Because the split is temporal rather than account-disjoint, these results mainly describe accounts already seen in training.

5. **Unseen categories are not scored (approved rule-only fallback).** The `__other__` indicator had no training rows. The first live run with the bundle scored the simulator's `demo_retail` category, which is an extrapolation and not a measured score. The API now records `invalid_features` / `CATEGORY_NOT_IN_TRAINING_VOCABULARY` for such categories and keeps the rule decision.

   Affected development decisions, preserved as stored (not deleted or rewritten). They are in the local development database only:
   - Merchant `demo-merchant-a`, simulator run `f169744e5a724d559db801277c9877c8` (external IDs `f169744e5a724d559db801277c9877c8-0` to `-29`), created 2026-11-28 06:42:17–06:42:18 UTC, model `fraud-txn-features-v1-61b6f9ff0483`. All 30 carry `status: scored` with category `demo_retail`, and each has one audit record and one version-2 event.
   - **7 decisions were changed by the model** from rule allow to review (`MODEL_FRAUD_SCORE_REVIEW`, amount 10000, probability 0.723–0.735):

     | external_id suffix | transaction_id |
     |---|---|
     | -0 | fb3c4736-359b-4664-a2e3-2b46f8c92c07 |
     | -3 | 4065b075-337d-4768-9ca2-ef767f0cb22c |
     | -6 | 0722edab-8c06-4fb7-a8a5-1c456103b875 |
     | -9 | 1568e14b-9307-4708-b256-808cfbf058b3 |
     | -21 | 1590e4f8-8f38-4cb0-bf0c-9b4fa702d18d |
     | -24 | 6013cbfb-07ab-456a-aa7b-510e3ec2dc00 |
     | -27 | 6c3adbfe-13c5-426c-bea0-d8d8cec56c98 |

   - The other 23 decisions equal their rule outcome: 3 allow (-12, -15, -18), 10 rule review and 10 rule block. They still contain an extrapolated `fraud_probability`, which should not be used for analysis.
   - Query: `SELECT id, external_id, decision FROM transactions WHERE decision->'model_assessment'->>'status'='scored' AND request->>'merchant_category'='demo_retail';`

## Controlled API scoring check (dataset replay)

Run on 2026-11-28 with `scripts/replay_dataset.py`. The traffic is synthetic dataset rows sent through the HTTP API. It is **not real customer traffic**. Its purpose is to check the serving path, not to re-estimate model quality: labels were not sent and no threshold was changed.

**Input.**
- Selection: 40 accounts (seed 7) drawn from accounts with rows in the window 2020-07-01 to 2020-07-08 (a test-period slice).
- Rows: every row of those accounts from 2020-06-01, so the window has complete 30-day history. That is 4,998 rows: 4,110 history-phase rows, which supply context and whose own history is truncated, and 888 window rows. The window rows are the evaluation rows; each has complete 30-day historical context.
- Values: real dataset categories, amounts, timestamps and card-to-account mapping.
- IDs: development merchant `dataset-replay-dev`. Each run uses its own ID prefix (`replay-<label>-<UTC time>-<hex>`), so its accounts, history and idempotency keys are fresh.

**Conditions.**
- Rows are sent one at a time in (occurred_at, event_id) order, with concurrency 1.
- Rules-only and model-enabled runs use identical selections and are interleaved (rules, model, model, rules).
- Client: httpx in the `trainer` container, calling the API container over the Compose network. Latency is measured client-side around each POST, so it includes the client, HTTP and Docker bridge overhead.
- Hardware: Apple M5 Pro host; Docker Desktop VM with 15 CPUs and 8 GB; one uvicorn worker.
- Warm-up: none was discarded. The history phase precedes the window in every run, and both phases are reported.

**Scoring results (model runs; identical in both repeats).**

| | History phase | Window |
|---|---|---|
| Requests / errors | 4,110 / 0 | 888 / 0 |
| Assessment status | 4,110 scored, 0 fallbacks | 888 scored, 0 fallbacks |
| Rule decisions kept | 4,030 allow, 17 review, 1 block | 883 allow, 3 review, 1 block |
| Model-escalated (allow → review) | 62 | 1 |
| XGBoost score: median / p90 / p99 / max | 2.1e-5 / 4.1e-4 / 0.343 / 0.9998 | 1.7e-5 / 1.8e-4 / 0.0069 / 0.087 |
| Scores ≥ threshold 0.0325 | 71 (9 already rule review/block) | 1 |
| Isolation Forest (shadow): median / p99 / max | 0.423 / 0.512 / 0.579 | 0.417 / 0.495 / 0.517 |
| Anomaly ≥ manifest threshold 0.5096 (would flag if enabled; did not change decisions) | 45 | 1 |
| Feature parity vs offline on the same replayed rows | 4,110 matched, max difference 0.0 | 888 matched, max difference 0.0 |
| Feature parity vs offline on the full dataset | differs for 4,077 rows (expected: history before 2020-06-01 was not replayed) | 888 matched, max difference 0.0 |

The minimum observed XGBoost score was 3.4e-7. No score was exactly 0.0 and none was null. Rules-only runs gave the same rule decisions, with all 4,998 recorded as `unavailable / MODEL_NOT_CONFIGURED`. All 19,992 replay events are schema version 2. None of the stored requests contains a label.

**Latency (ms, client-side, concurrency 1, 0 errors in all runs).**

| Run | Phase | n | p50 | p95 | p99 | max |
|---|---|---|---|---|---|---|
| rules-only #1 (`…065722-ab30e9`) | history | 4,110 | 6.67 | 13.42 | 18.97 | 94.9 |
| | window | 888 | 9.67 | 22.35 | 29.42 | 64.0 |
| model #1 (`…065839-5d332f`) | history | 4,110 | 12.69 | 29.76 | 44.27 | 406.8 |
| | window | 888 | 13.88 | 23.66 | 41.27 | 52.0 |
| model #2 (`…070051-26cd48`) | history | 4,110 | 15.33 | 43.59 | 82.01 | 2153.9 |
| | window | 888 | 14.31 | 32.68 | 47.59 | 97.1 |
| rules-only #2 (`…070306-3fa841`) | history | 4,110 | 5.73 | 12.31 | 19.33 | 64.6 |
| | window | 888 | 5.67 | 10.23 | 18.73 | 29.3 |

In this setup, model scoring (history query plus XGBoost and Isolation Forest inference) added roughly 4–10 ms at the median (pairwise p50 differences ranged from 4.2 to 9.6 ms). The tail varied a lot between repeats: p99 was 41–82 ms with the model and 19–29 ms without. The 2.15 s and about 1 s outliers in model #2 were not investigated. These are single-machine development measurements with small window samples, not capacity or production latency figures.

## Verification

- Training/serving parity: the serving implementation (`app/features.py`) and the bulk implementation (`ml/features.py`) gave identical values (maximum absolute difference 0.0) on 3,088 rows: 2,000 random test rows, 1,000 random training rows, and every same-second tie row.
- Bundle reload: reloading the saved bundle with checksum verification reproduced the evaluated test scores exactly (maximum difference 0.0 for all three models).
- Reproducibility: see docs/STATUS.md.

## Limitations

- Synthetic single-generator data with unusually regular fraud. Do not quote these numbers as production performance.
- Hour-of-day was excluded for timezone reasons (see data card), even though it is highly predictive in this dataset.
- XGBoost probabilities are not calibrated. The 0.0325 review threshold is a ranking cut-off under a review budget, not a 3% fraud probability.
- The 30-day label-maturity gap is assumed. The data has no label timestamps.
- Thresholds use one validation window and one test window, with no rolling backtest.
- Policy results in the test table are offline replays. The API check above covers one 7-day synthetic slice of 40 accounts; it is not a load test and not real traffic.

---
doc_id: pb-model-score-interpretation
version: 1
title: Interpreting model scores and fallbacks
source: Synthetic playbook written for the RiskLens demonstration project
license: CC0-1.0
synthetic: true
---
# Interpreting model scores and fallbacks

## Fraud probability
The XGBoost fraud_probability is an uncalibrated ranking score trained on synthetic data. A value above fraud_review_threshold sends an otherwise allowed transaction to review (MODEL_FRAUD_SCORE_REVIEW). Do not describe it as the probability that the transaction is fraud.

## Anomaly score
The Isolation Forest anomaly_score is recorded in shadow mode. It never changes decisions and it is not a probability. Its known weakness is that it follows seasonal volume. Mention it only as context.

## Fallbacks
When model_assessment.status is not scored, the decision is rule-only and fallback_reason explains why, for example FEATURE_PIPELINE_BEHIND or CATEGORY_NOT_IN_TRAINING_VOCABULARY. Missing scores are null, never zero, and a missing score is not evidence of low risk.

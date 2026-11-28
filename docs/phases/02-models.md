# Fraud models and data

Add reproducible classical ML while preserving the API contract.

1. Follow DATA_PLAN.md and select a licensed dataset with usable serving features. Write DATA_CARD.md before training.

2. Build one shared preprocessing/feature contract for training and serving. Document missingness, units, timestamps, label delay, and account identity.

3. Train baseline and XGBoost using temporal splits and training-only preprocessing. Evaluate class imbalance with PR-AUC and recall at review capacity.

4. Train Isolation Forest separately and retain its anomaly score. Define a policy that routes anomaly-only findings to review.

5. Persist model/preprocessor versions, checksums, feature schema, training data version and evaluation report. Load trusted local artifacts only.

6. Add model score and feature provenance to responses/events through a versioned schema change. Test invalid or stale features and model-unavailable fallback.

7. Gate completion on reproducible runs and training-serving parity.

Finish by updating docs/STATUS.md with evidence and remaining limitations.

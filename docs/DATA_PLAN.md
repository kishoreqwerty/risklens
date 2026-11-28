# Data and model plan

## Demonstration data

Use the synthetic simulator for repeatable API and recovery scenarios. It includes ordinary transactions and amount-threshold triggers. These labels describe the scenario and rule outcome, not proven fraud. Add realistic false positives, bursts, delayed events, duplicate updates, and account takeovers in Phase 2.

Plaid Sandbox is a later optional connector. Normalize added, modified, and removed transaction updates. Persist sync cursors only after durable ingestion. Sandbox data is test data, and sync arrival time is not payment authorization time.

## Model data selection gate

Choose a labeled dataset only after checking its license, feature definitions, timestamp resolution, account identifiers, and label availability. PaySim is synthetic and supports account-oriented experiments. IEEE-CIS is anonymized competition data with access/license constraints and fields that may not map to Plaid. Do not train a model on unavailable fields and fill them with invented production values.

Keep an offline dataset benchmark separate from a demo model unless feature semantics align. Store provenance, checksum, license reference, schema, sampling logic, and limitations in a data card. Keep raw datasets out of Git by default.

## Modeling

Establish a rules/logistic-regression baseline, then train XGBoost. Fit Isolation Forest on an appropriate training reference population and evaluate its anomaly signal separately. Its score is not a calibrated fraud probability. An anomaly alone routes to review.

Use chronological splits where time is available. Fit preprocessing only on training data. Document account overlap across splits; use group-disjoint evaluation when testing unseen accounts. Construct historical features using only information available before the transaction and respect label delay.

Version preprocessing with models. Tune decision thresholds on validation data using recall at an explicit false-positive or review-capacity constraint. Evaluate once on the held-out test set, then report uncertainty and failure slices.

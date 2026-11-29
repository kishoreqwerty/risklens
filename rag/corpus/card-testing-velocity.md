---
doc_id: pb-card-testing-velocity
version: 1
title: Card testing and transaction velocity
source: Synthetic playbook written for the RiskLens demonstration project
license: CC0-1.0
synthetic: true
---
# Card testing and transaction velocity

## What the pattern looks like
Card testing is a burst of small or similar transactions on one account in a short period, used to check whether stolen card details work. In RiskLens data it appears as a high `prior_count_1h` or `prior_count_24h` in the decision-time features, often with low amounts followed by a larger purchase.

## What to check
Compare the decision-time velocity counts with the account's usual activity over the previous 30 days. Look at whether the burst spans several merchant categories, and whether a larger amount followed the small ones. Check whether any transactions arrived late: history retrieved now can contain transactions that were not visible when the decision was made.

## Legitimate explanations
Several purchases in a short period can be legitimate: a customer splitting a basket, retrying after a declined payment, buying several gift cards for a holiday, or a subscription service charging multiple items at once. A velocity signal alone does not establish fraud.

## Evidence standard
State velocity using the stored counts and their window. Do not infer counts that were not computed. If decision-time features are missing, say so and use retrieved history only as a later view.

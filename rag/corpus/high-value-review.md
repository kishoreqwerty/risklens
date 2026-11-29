---
doc_id: pb-high-value-review
version: 1
title: Reviewing high-value transactions
source: Synthetic playbook written for the RiskLens demonstration project
license: CC0-1.0
synthetic: true
---
# Reviewing high-value transactions

## Rule thresholds
RiskLens demonstration rules send transactions at or above the configured review amount to review and those at or above the block amount to a simulated block. These thresholds are demonstration settings, not calibrated policy. The reason codes AMOUNT_REVIEW_THRESHOLD and AMOUNT_BLOCK_THRESHOLD identify them.

## What to check
Compare the amount with the account's own history rather than with a global threshold. Check whether the account previously made purchases of similar size, and whether the category usually involves large amounts, such as travel.

## Legitimate explanations
High-value purchases include travel bookings, electronics, furniture and annual payments. A first large purchase on a long-standing account is often legitimate.

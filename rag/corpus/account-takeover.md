---
doc_id: pb-account-takeover
version: 1
title: Account takeover indicators
source: Synthetic playbook written for the RiskLens demonstration project
license: CC0-1.0
synthetic: true
---
# Account takeover indicators

## What the pattern looks like
After an account is taken over, spending often changes abruptly: a merchant category the account has never used, an amount far above its usual range, or activity at unusual times after a quiet period.

## What to check
Compare the transaction category with the categories the account used in the prior 30 days. Compare the amount with the account median. Note the time since the previous transaction (`log_seconds_since_prior`). RiskLens does not store device, location or login data, so those common takeover signals are unavailable and must be listed as missing information.

## Legitimate explanations
New categories and higher amounts are common for legitimate reasons: travel, a one-off large purchase, a new household need, or seasonal shopping. Treat a category change as a prompt for verification, not as proof.

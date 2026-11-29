---
doc_id: pb-case-handling
version: 1
title: Case handling and evidence standards
source: Synthetic playbook written for the RiskLens demonstration project
license: CC0-1.0
synthetic: true
---
# Case handling and evidence standards

## Scope of an investigation summary
An investigation summary helps an analyst review one case. It does not change the payment decision, it performs no financial action, and it does not record the analyst disposition.

## Evidence references
Every observed signal should cite the evidence IDs it is based on. A valid evidence ID shows that the evidence exists. It does not show that the claim is correct; the analyst checks that.

## Insufficient evidence
If decision details, features or history are unavailable, say what is missing and mark the outcome insufficient_evidence instead of guessing.

## Decision-time versus later data
Decision-time features were stored when the decision was made. Account history retrieved during an investigation can include transactions that arrived later. Keep the two views separate.

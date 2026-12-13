-- Phase 7: candidate (shadow) model scoring. When MODEL_CANDIDATE_BUNDLE_PATH is set, the API scores a candidate
-- bundle on the same decision-time features as the serving model and records the result here, separately from
-- the decision (which keeps the serving model's assessment and is what idempotent replays return). NULL for
-- transactions decided without a configured candidate, including every transaction before this migration.
ALTER TABLE transactions ADD COLUMN candidate_assessment JSONB;

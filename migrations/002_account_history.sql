-- Indexed history lookup for request-time model features (txn-features-v1).
-- Values are copied from the stored, already-validated request JSON. Stored decisions,
-- audit records and outbox events are not modified.
ALTER TABLE transactions ADD COLUMN account_id TEXT, ADD COLUMN occurred_at TIMESTAMPTZ;
UPDATE transactions
SET account_id = request->>'account_id', occurred_at = (request->>'occurred_at')::timestamptz;
ALTER TABLE transactions ALTER COLUMN account_id SET NOT NULL, ALTER COLUMN occurred_at SET NOT NULL;
CREATE INDEX transactions_account_history ON transactions (merchant_id, account_id, occurred_at);

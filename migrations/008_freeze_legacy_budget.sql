-- Phase 6: live-call accounting moved to a separate ledger database (migrations_ledger/).
-- The old singleton live_token_budget row is kept exactly as it is (in risklens_test it holds
-- the Phase 4 live-test charge of 38,851 tokens) and is frozen so that no code or test fixture
-- can reset or change it again.
CREATE FUNCTION legacy_live_budget_frozen() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'live_token_budget is frozen historical accounting (Phase 6); use the ledger database';
END $$;
CREATE TRIGGER live_token_budget_frozen BEFORE INSERT OR UPDATE OR DELETE ON live_token_budget
    FOR EACH ROW EXECUTE FUNCTION legacy_live_budget_frozen();
CREATE TRIGGER live_token_budget_frozen_truncate BEFORE TRUNCATE ON live_token_budget
    FOR EACH STATEMENT EXECUTE FUNCTION legacy_live_budget_frozen();

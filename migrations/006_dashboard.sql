-- Phase 5: analyst dispositions and inspectable investigation evidence. Existing rows unchanged.

-- Escalation is a case status (needs senior review); it is independent of the fraud label.
ALTER TABLE review_cases DROP CONSTRAINT review_cases_case_status_check;
ALTER TABLE review_cases ADD CONSTRAINT review_cases_case_status_check
    CHECK (case_status IN ('open', 'in_review', 'escalated', 'closed'));
ALTER TABLE review_cases ADD COLUMN closed_at TIMESTAMPTZ;
ALTER TABLE review_cases ADD CONSTRAINT review_cases_closed_at_check
    CHECK ((case_status = 'closed') = (closed_at IS NOT NULL));
CREATE INDEX review_cases_merchant_created ON review_cases (merchant_id, created_at DESC, id DESC);

-- The exact evidence items the agent's tools returned during a run (bounded by the tool
-- result limits), so cited evidence stays inspectable even if account history changes later.
ALTER TABLE investigation_jobs ADD COLUMN evidence_snapshot JSONB;

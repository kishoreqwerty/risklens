-- Phase 6 tracing: W3C trace context ({"traceparent": ...}) captured when a job is created, so the
-- worker's execution span joins the trace of the API request that created it. NULL when tracing is
-- off and for older jobs. Holds only trace and span IDs.
ALTER TABLE investigation_jobs ADD COLUMN trace_context JSONB;

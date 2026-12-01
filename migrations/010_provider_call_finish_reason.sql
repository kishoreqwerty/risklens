-- Phase 6 diagnostics: the provider's finish reason per call (e.g. "stop", "tool_calls", "length"),
-- so a truncated output can be confirmed from the record rather than inferred from token counts.
-- NULL for older rows and for calls that ended without a response.
ALTER TABLE provider_calls ADD COLUMN finish_reason TEXT;

export type Decision = "allow" | "review" | "block";
export type CaseStatus = "open" | "in_review" | "escalated" | "closed";
export type JobStatus = "queued" | "running" | "completed" | "incomplete" | "failed";
export type DispositionAction = "confirm_fraud" | "false_positive" | "escalate" | "close";

export interface ModelAssessment {
  status: "scored" | "unavailable" | "stale_features" | "invalid_features";
  model_version?: string | null;
  feature_schema_version?: string | null;
  feature_as_of?: string | null;
  feature_source?: string | null;
  fraud_probability?: number | null;
  fraud_review_threshold?: number | null;
  anomaly_score?: number | null;
  anomaly_policy_enabled?: boolean;
  fallback_reason?: string | null;
}

export interface Money {
  amount_minor: number | null;
  amount_major: string | null;
  currency: string | null;
  amount_major_note?: string | null;
}

/** GET /v1/transaction-summaries row. case_id is null for allowed transactions and until the case consumer runs. */
export interface TransactionSummary extends Money {
  transaction_id: string;
  external_id: string;
  account_id: string;
  merchant_category: string | null;
  occurred_at: string | null;
  decision: Decision;
  simulated_action: "none" | "simulated_block";
  reason_codes: string[];
  rules_version: string;
  model_status: string | null;
  fraud_probability: number | null;
  decided_at: string;
  case_id: string | null;
  case_status: string | null;
}

export interface CaseView extends Money {
  case_id: string;
  transaction_id: string;
  account_id: string;
  external_id: string | null;
  decision: "review" | "block";
  simulated_action: "none" | "simulated_block";
  reason_codes: string[];
  rules_version: string;
  rules_digest: string;
  model_assessment: ModelAssessment | null;
  case_status: CaseStatus;
  analyst_disposition: string | null;
  disposition_by: string | null;
  disposition_at: string | null;
  closed_at: string | null;
  version: number;
  created_by: string;
  decision_created_at: string;
  created_at: string;
  merchant_category: string | null;
  occurred_at: string | null;
  allowed_actions: DispositionAction[];
  latest_investigation: { job_id: string; status: JobStatus; status_reason: string | null; provider: string | null } | null;
}

export interface EvidenceItem {
  evidence_id: string;
  snapshot: "decision_time" | "retrieved_now";
  data: Record<string, unknown> | null;
  note?: string | null;
}

export interface ToolResult {
  evidence: EvidenceItem[];
  note?: string;
}

export interface CaseEvidence {
  transaction: ToolResult;
  history: ToolResult;
  patterns: ToolResult;
}

export interface Cited {
  signal?: string;
  explanation?: string;
  description?: string;
  evidence_ids: string[];
}

export interface InvestigationResultBody {
  case_id: string;
  outcome: "complete" | "insufficient_evidence";
  summary?: string;
  answer?: string;
  observed_signals?: Cited[];
  supporting_evidence?: Cited[];
  evidence_references: string[];
  plausible_legitimate_explanations?: Cited[];
  conflicting_evidence?: Cited[];
  recommended_analyst_checks?: string[];
  missing_information: string[];
  limitations: string[];
}

export interface Validation {
  guidance_retrieved?: boolean;
  guidance_note?: string | null;
  required_evidence?: string[];
  required_evidence_missing?: string[];
  note?: string;
  [key: string]: unknown;
}

export interface Job {
  job_id: string;
  case_id: string;
  kind: "investigation" | "question";
  status: JobStatus;
  status_reason: string | null;
  question: { intent: string; question: string } | null;
  attempts: number;
  versions: Record<string, unknown>;
  result: { result?: InvestigationResultBody; validation?: Validation; detail?: string; rejected_submission?: string } | null;
  usage: Record<string, unknown>;
  actions: Array<{ round?: number; tool: string; error?: string | null; accepted?: boolean; evidence_ids?: string[] }>;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  /** Versions the API requested; recorded=false means derived from the idempotency key (jobs before migration 007). */
  requested_versions?: Record<string, string> | null;
  requested_versions_recorded?: boolean;
  /** Why no worker runs this waiting job, as recorded by a worker that refused it (Phase 7). */
  waiting_reason?: "VERSION_MISMATCH" | "LEGACY_UNVERSIONED" | null;
  waiting_detail?: { requested_versions?: Record<string, string> | null; worker_versions?: Record<string, string> } | null;
  waiting_since?: string | null;
}

export interface Overview {
  range: { field: string; from: string | null; to: string | null; label: string | null; basis?: string };
  transactions: { total: number; by_decision: Record<string, number> };
  cases: { total: number; by_status: Record<string, number>; by_disposition: Record<string, number>; by_simulated_action: Record<string, number> };
  investigations: { total: number; by_status: Record<string, number>; by_provider?: Record<string, Record<string, number>> };
  data_note: string;
}

export interface HistoryRecord {
  audit_id: number;
  event_type: string;
  payload: Record<string, unknown>;
  created_at: string;
}

export type Role = "viewer" | "analyst";

export interface Membership {
  merchant_id: string;
  role: Role;
}

/** GET /v1/whoami for a signed-in analyst (session cookie). */
export interface AnalystIdentity {
  identity: "analyst";
  email: string;
  name: string | null;
  subject: string;
  issuer: string;
  memberships: Membership[];
  /** permissions per role, from the server's permission matrix */
  permissions: Record<string, string[]>;
  csrf_token: string;
  expires_at: string;
  idle_expires_at: string;
}

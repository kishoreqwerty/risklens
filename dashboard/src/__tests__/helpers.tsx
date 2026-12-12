import { render } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import type { RiskLensApi } from "../api/client";
import type { AnalystIdentity, CaseView, Job, Role } from "../api/types";
import { AuthProvider } from "../auth";

export function makeIdentity(role: Role = "analyst"): AnalystIdentity {
  return {
    identity: "analyst", email: "ana@example.test", name: "Ana", subject: "sub-1", issuer: "https://idp.example.test",
    memberships: [{ merchant_id: "m-test", role }],
    permissions: { viewer: ["data:read"], analyst: ["data:read", "jobs:start", "cases:dispose"] },
    csrf_token: "csrf", expires_at: "2026-11-30T08:00:00Z", idle_expires_at: "2026-11-30T00:30:00Z",
  };
}

export function renderWithApi(ui: ReactNode, api: Partial<RiskLensApi>, path = "/", role: Role = "analyst") {
  const initial = { api: api as RiskLensApi, identity: makeIdentity(role) };
  return render(<AuthProvider initial={initial}><MemoryRouter initialEntries={[path]}>{ui}</MemoryRouter></AuthProvider>);
}

export function makeCase(overrides: Partial<CaseView> = {}): CaseView {
  return {
    case_id: "11111111-1111-1111-1111-111111111111", transaction_id: "22222222-2222-2222-2222-222222222222",
    account_id: "acct-1", external_id: "ext-1", decision: "review", simulated_action: "none",
    reason_codes: ["AMOUNT_REVIEW_THRESHOLD"], rules_version: "demo-rules-v1", rules_digest: "d",
    model_assessment: { status: "unavailable", fraud_probability: null, anomaly_score: null, fallback_reason: "MODEL_NOT_CONFIGURED" },
    case_status: "open", analyst_disposition: null, disposition_by: null, disposition_at: null, closed_at: null,
    version: 2, created_by: "case_consumer", decision_created_at: "2026-11-29T00:00:00Z", created_at: "2026-11-29T00:00:01Z",
    merchant_category: "travel", occurred_at: "2026-11-29T00:00:00Z", amount_minor: 100000, amount_major: "1000.00",
    currency: "USD", allowed_actions: ["confirm_fraud", "false_positive", "escalate", "close"], latest_investigation: null,
    ...overrides,
  };
}

export function makeJob(overrides: Partial<Job> = {}): Job {
  return {
    job_id: "33333333-3333-3333-3333-333333333333", case_id: "11111111-1111-1111-1111-111111111111",
    kind: "investigation", status: "completed", status_reason: "OK", question: null, attempts: 1,
    versions: { provider: "openai", model: "test-model", live: true, agent_version: "react-agent-v3", prompt_version: "investigation-prompt-v3" },
    result: null, usage: {}, actions: [], created_at: "2026-11-29T00:00:00Z", started_at: null, finished_at: null,
    ...overrides,
  };
}

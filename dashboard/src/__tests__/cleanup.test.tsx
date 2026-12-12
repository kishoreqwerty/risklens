import { screen, within } from "@testing-library/react";
import { Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import type { CaseEvidence, HistoryRecord, Overview as OverviewData } from "../api/types";
import { JobResult } from "../components/JobResult";
import { evidenceLabel, formatDatePrecise, humanize, indicatorState, millisBetween } from "../format";
import { AuditEntry, CaseDetail } from "../pages/CaseDetail";
import { Overview } from "../pages/Overview";
import { makeCase, makeJob, renderWithApi } from "./helpers";

const CASE = makeCase().case_id;

describe("evidence labels", () => {
  it("are readable and tell history rows apart", () => {
    expect(evidenceLabel("ev:txn:abc:decision")).toBe("Original decision");
    expect(evidenceLabel("ev:txn:abc:decision_features")).toBe("Decision-time features");
    expect(evidenceLabel("ev:hist:case-1:30d")).toBe("Account history (30-day window)");
    expect(evidenceLabel("ev:pattern:case-1:amount_far_above_window_median")).toBe("Indicator: Amount far above window median");
    const a = evidenceLabel("ev:txn:11111111-2222-3333-4444-555555555555:summary");
    const b = evidenceLabel("ev:txn:99999999-2222-3333-4444-555555555555:summary");
    expect(a).toBe("History: transaction 11111111");
    expect(a).not.toBe(b);
    expect(evidenceLabel("ev:doc:playbook-velocity#2")).toBe("Playbook playbook-velocity#2");
  });

  it("keeps codes exact when making field names readable", () => {
    expect(humanize("AMOUNT_REVIEW_THRESHOLD")).toBe("AMOUNT_REVIEW_THRESHOLD");
    expect(humanize("prior_30d_median_amount")).toBe("Prior 30d median amount");
  });
});

describe("indicator states", () => {
  it("marks a missing model score as not evaluated, but a zero score as evaluated", () => {
    expect(indicatorState({ indicator: "model_score_above_threshold", triggered: false, status: "unavailable",
      fraud_probability: null }).state).toBe("not_evaluated");
    expect(indicatorState({ indicator: "model_score_above_threshold", triggered: false, status: "scored",
      fraud_probability: 0 }).state).toBe("not_triggered");
    expect(indicatorState({ indicator: "high_short_term_velocity", triggered: false, available: false }).state).toBe("not_evaluated");
    expect(indicatorState({ indicator: "amount_far_above_window_median", triggered: false,
      prior_30d_median_amount_minor: null }).state).toBe("not_evaluated");
    expect(indicatorState({ indicator: "rule_triggered", triggered: true }).state).toBe("triggered");
  });
});

describe("timestamps", () => {
  it("show milliseconds and the gap for same-second events", () => {
    expect(formatDatePrecise("2026-11-28T19:12:04.148112+00:00")).toBe("2026-11-28 19:12:04.148 UTC");
    expect(millisBetween("2026-11-28T19:12:04.148112+00:00", "2026-11-28T19:12:04.508045+00:00")).toBe(360);
  });
});

describe("case page evidence", () => {
  const evidence: CaseEvidence = {
    transaction: { evidence: [] },
    history: { note: "History is retrieved now.", evidence: [
      { evidence_id: "ev:hist:c:30d", snapshot: "retrieved_now", data: {} },
      { evidence_id: "ev:txn:h1:summary", snapshot: "retrieved_now", data: { occurred_at: "2026-11-29T00:00:00.148+00:00",
        amount_minor: 500000, amount_major: "5000.00", currency: "USD", merchant_category: "retail", decision: "block",
        arrived_after_decision: false } },
      { evidence_id: "ev:txn:h2:summary", snapshot: "retrieved_now", data: { occurred_at: "2026-11-28T22:00:00+00:00",
        amount_minor: 2500, amount_major: "25.00", currency: "USD", merchant_category: "retail", decision: "allow",
        arrived_after_decision: true } },
    ] },
    patterns: { evidence: [
      { evidence_id: "ev:pattern:c:model_score_above_threshold", snapshot: "retrieved_now",
        data: { indicator: "model_score_above_threshold", triggered: false, status: "unavailable", fraud_probability: null } },
      { evidence_id: "ev:pattern:c:rule_triggered", snapshot: "retrieved_now", data: { indicator: "rule_triggered", triggered: true } },
    ] },
  };

  it("flags a same-second history row, shows arrivals plainly and never says Not triggered for a missing score", async () => {
    const api = { case: vi.fn(async () => makeCase({ occurred_at: "2026-11-29T00:00:00.508+00:00" })),
      evidence: vi.fn(async () => evidence), history: vi.fn(async () => []),
      investigations: vi.fn(async () => []), questions: vi.fn(async () => []) };
    renderWithApi(<Routes><Route path="/cases/:caseId" element={<CaseDetail />} /></Routes>, api, `/cases/${CASE}`);
    const badge = await screen.findByText("Same second as case");
    expect(badge.closest("td")).toHaveTextContent("2026-11-29 00:00:00.148 UTC");
    expect(badge).toHaveAttribute("title", expect.stringContaining("0.360 s before the case transaction"));
    expect(screen.getByText("No (arrived later)")).toBeInTheDocument();
    const indicators = screen.getByText("Model score above threshold").closest("li")!;
    expect(indicators).toHaveTextContent("Not evaluated");
    expect(indicators).not.toHaveTextContent("Not triggered");
    expect(screen.getByText("Rule triggered").closest("li")).toHaveTextContent("Triggered");
  });
});

describe("audit history", () => {
  const change = (note: string): HistoryRecord => ({
    audit_id: 1, event_type: "case.disposition_changed", created_at: "2026-11-29T20:23:12Z",
    payload: { action: "false_positive", note, previous: { case_status: "open", analyst_disposition: null, version: 1 },
      current: { case_status: "in_review", analyst_disposition: "legitimate", version: 2 },
      actor: { type: "merchant_api_key", merchant_id: "demo-merchant-a", individual_identity: null } },
  });

  it("shows the saved note, the transition and historical merchant-key attribution", () => {
    renderWithApi(<ol><AuditEntry record={change("UI test on synthetic data.")} /></ol>, {});
    const item = screen.getByRole("listitem");
    expect(item).toHaveTextContent("False positive");
    expect(item).toHaveTextContent("Status Open → In review · Label Unlabeled → False positive");
    expect(item).toHaveTextContent("merchant API key (demo-merchant-a) · no individual analyst recorded");
    expect(item).toHaveTextContent("Note: UI test on synthetic data.");
  });

  it("renders notes as text, never as HTML", () => {
    const { container } = renderWithApi(<ol><AuditEntry record={change('<img src=x onerror="alert(1)"><b>bold</b>')} /></ol>, {});
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("b")).toBeNull();
    expect(screen.getByRole("listitem")).toHaveTextContent('<img src=x onerror="alert(1)"><b>bold</b>');
  });

  it("says when no note was saved instead of inventing one", () => {
    renderWithApi(<ol><AuditEntry record={change("")} /></ol>, {});
    expect(screen.getByRole("listitem")).toHaveTextContent("No note");
  });
});

describe("version compatibility", () => {
  const v3 = { agent_version: "react-agent-v3", prompt_version: "investigation-prompt-v3", tool_schema_version: "tools-v3" };

  it("warns when a job ran with versions other than those requested", () => {
    renderWithApi(<JobResult caseId={CASE} job={makeJob({ requested_versions: v3,
      versions: { provider: "fake", agent_version: "react-agent-v1", prompt_version: "investigation-prompt-v1" } })} />, {});
    expect(screen.getByRole("alert")).toHaveTextContent("react-agent-v3 requested, react-agent-v1 ran");
  });

  it("does not warn when the versions match", () => {
    renderWithApi(<JobResult caseId={CASE} job={makeJob({ requested_versions: v3, versions: { provider: "fake", ...v3 } })} />, {});
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

describe("overview", () => {
  const data: OverviewData = {
    range: { field: "decision time (transactions.created_at)", from: null, to: null, label: "All time",
      basis: "Every count is filtered by when the transaction was decided. Cases and investigation jobs are counted by their transaction's decision time, not by when the case was created or the job was requested or run." },
    transactions: { total: 10, by_decision: { allow: 5, review: 5 } },
    cases: { total: 5, by_status: { open: 5 }, by_disposition: { unlabeled: 5 }, by_simulated_action: { none: 5 } },
    investigations: { total: 3, by_status: { completed: 2, failed: 1 },
      by_provider: { fake: { completed: 2 }, no_provider: { failed: 1 } } },
    data_note: "Synthetic data; payment actions are simulated.",
  };

  it("labels total cases, explains the time basis and separates fake from live runs", async () => {
    renderWithApi(<Overview />, { overview: vi.fn(async () => data) });
    expect(await screen.findByText("Total cases")).toBeInTheDocument();
    expect(screen.getByText(/not by when the case was created or the job was requested or run/)).toBeInTheDocument();
    const breakdown = screen.getByText("Investigation jobs by provider").closest("section")!;
    const fakeRow = within(breakdown).getByText(/Fake provider/).closest("tr")!;
    expect(fakeRow).toHaveTextContent("2");
    const liveRow = within(breakdown).getByText("Live model").closest("tr")!;
    expect(within(liveRow).getAllByText("0")).toHaveLength(4);
    expect(breakdown).toHaveTextContent("do not show that a live-model investigation succeeded");
  });
});

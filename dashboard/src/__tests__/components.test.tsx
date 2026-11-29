import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client";
import type { CaseEvidence } from "../api/types";
import { JobResult } from "../components/JobResult";
import { CaseDetail, DispositionPanel, InvestigationPanel } from "../pages/CaseDetail";
import { Transactions } from "../pages/Transactions";
import { Route, Routes } from "react-router-dom";
import { makeCase, makeJob, renderWithApi } from "./helpers";

const CASE = "11111111-1111-1111-1111-111111111111";
const result = {
  case_id: CASE, outcome: "complete" as const, summary: "USD 1000.00 travel purchase met the review threshold.",
  observed_signals: [{ signal: "Amount met review threshold", evidence_ids: ["ev:txn:t:decision"] }],
  evidence_references: ["ev:txn:t:decision"], plausible_legitimate_explanations: [],
  conflicting_evidence: [{ description: "Amount vs routine history", evidence_ids: ["ev:txn:t:decision", "ev:hist:c:30d"] }],
  recommended_analyst_checks: [], missing_information: ["No device data"], limitations: ["Synthetic data"],
};

describe("investigation results", () => {
  it("labels fake-provider output as not a model investigation", () => {
    renderWithApi(<JobResult caseId={CASE} job={makeJob({ versions: { provider: "fake", model: "fake-heuristic-v1" } })} />, {});
    expect(screen.getByRole("note")).toHaveTextContent("not a model investigation");
  });

  it("labels a live run with its recorded model and never as fake", () => {
    renderWithApi(<JobResult caseId={CASE} job={makeJob()} />, {});
    expect(screen.getByRole("note")).toHaveTextContent("Live model run: test-model on synthetic data.");
    expect(screen.queryByText(/not a model investigation/)).toBeNull();
  });

  it("marks incomplete runs as not accepted and shows the reason", () => {
    renderWithApi(<JobResult caseId={CASE} job={makeJob({ status: "incomplete", status_reason: "MODEL_REPORTED_INSUFFICIENT_EVIDENCE",
      result: { result, validation: { guidance_retrieved: false } } })} />, {});
    expect(screen.getByText("Incomplete")).toBeInTheDocument();
    expect(screen.getByText(/not accepted as complete/)).toBeInTheDocument();
    expect(screen.getByText("MODEL_REPORTED_INSUFFICIENT_EVIDENCE")).toBeInTheDocument();
    expect(screen.getByText(/Guidance retrieved:/).textContent).toContain("no");
    expect(screen.getByText("Conflicting evidence")).toBeInTheDocument();
  });

  it.each([
    ["PROVIDER_DISABLED", /No investigation provider is configured/],
    ["LIVE_TOKEN_BUDGET_EXHAUSTED", /live-call token budget is used up/],
  ])("explains failed runs: %s", (reason, text) => {
    renderWithApi(<JobResult caseId={CASE} job={makeJob({ status: "failed", status_reason: reason,
      result: { detail: "detail text" } })} />, {});
    expect(screen.getByText("Failed")).toBeInTheDocument();
    expect(screen.getByText(text)).toBeInTheDocument();
  });

  it("opens cited evidence from the run's snapshot", async () => {
    const jobEvidence = vi.fn(async () => ({ recorded: true, note: null, items: {
      "ev:txn:t:decision": { evidence_id: "ev:txn:t:decision", snapshot: "decision_time", data: { decision: "review" } } } }));
    renderWithApi(<JobResult caseId={CASE} job={makeJob({ result: { result } })} />, { jobEvidence });
    const cite = screen.getAllByTitle(/Inspect cited evidence/)[0];
    expect(cite).toHaveTextContent("Original decision");  // readable label instead of the raw ID
    expect(cite).toHaveAttribute("title", "Inspect cited evidence (ev:txn:t:decision)");
    await userEvent.click(cite);
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Decision-time snapshot");
    expect(dialog).toHaveTextContent("ID: ev:txn:t:decision");  // full ID kept
    expect(within(dialog).getByText("Decision", { selector: "dt" })).toBeInTheDocument();
    expect(within(dialog).getByText("Raw JSON (exact saved evidence)")).toBeInTheDocument();
    expect(dialog).toHaveTextContent('"decision": "review"');  // exact saved JSON, collapsed by default
  });
});

describe("investigation panel", () => {
  it("sends one request for repeated clicks", async () => {
    let resolve: (job: ReturnType<typeof makeJob>) => void = () => {};
    const startInvestigation = vi.fn(() => new Promise<ReturnType<typeof makeJob>>((r) => { resolve = r; }));
    const api = { investigations: vi.fn(async () => []), startInvestigation, job: vi.fn() };
    renderWithApi(<InvestigationPanel caseId={CASE} onFinished={() => {}} />, api);
    const button = await screen.findByRole("button", { name: "Start investigation" });
    await userEvent.click(button);
    await userEvent.click(button);
    expect(startInvestigation).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "Starting…" })).toBeDisabled();
    resolve(makeJob({ status: "failed", status_reason: "PROVIDER_DISABLED" }));
    expect(await screen.findByText(/No investigation provider is configured/)).toBeInTheDocument();
  });

  it("sends one request for two clicks in the same tick", async () => {
    const startInvestigation = vi.fn(() => new Promise<ReturnType<typeof makeJob>>(() => {}));
    const api = { investigations: vi.fn(async () => []), startInvestigation, job: vi.fn() };
    renderWithApi(<InvestigationPanel caseId={CASE} onFinished={() => {}} />, api);
    const button = await screen.findByRole("button", { name: "Start investigation" });
    act(() => { button.click(); button.click(); });
    expect(startInvestigation).toHaveBeenCalledTimes(1);
  });
});

describe("dispositions", () => {
  it("reports a version conflict instead of overwriting", async () => {
    const dispose = vi.fn(async () => {
      throw new ApiError(409, "Case was changed by another request", "VERSION_CONFLICT",
        { code: "VERSION_CONFLICT", current_version: 3 });
    });
    const onReload = vi.fn();
    renderWithApi(<DispositionPanel item={makeCase()} onChanged={() => {}} onReload={onReload} />, { dispose });
    await userEvent.click(screen.getByRole("button", { name: "Confirm fraud" }));
    expect(dispose).toHaveBeenCalledWith(CASE, "confirm_fraud", 2, "");
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("now version 3; you saw version 2");
    expect(alert).toHaveTextContent("Your change was not applied");
    await userEvent.click(screen.getByRole("button", { name: "Load latest" }));
    expect(onReload).toHaveBeenCalled();
  });

  it("sends one disposition for two clicks in the same tick", () => {
    const dispose = vi.fn(() => new Promise<never>(() => {}));
    renderWithApi(<DispositionPanel item={makeCase()} onChanged={() => {}} onReload={() => {}} />, { dispose });
    const button = screen.getByRole("button", { name: "Confirm fraud" });
    act(() => { button.click(); button.click(); });
    expect(dispose).toHaveBeenCalledTimes(1);
  });

  it("disables actions while the case is reloading", () => {
    renderWithApi(<DispositionPanel item={makeCase()} refreshing onChanged={() => {}} onReload={() => {}} />, { dispose: vi.fn() });
    expect(screen.getByRole("button", { name: "Confirm fraud" })).toBeDisabled();
  });

  it("offers no actions on a closed case", () => {
    renderWithApi(<DispositionPanel item={makeCase({ case_status: "closed", allowed_actions: [] })}
                                    onChanged={() => {}} onReload={() => {}} />, {});
    expect(screen.getByText(/no further actions are allowed/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Close case" })).toBeNull();
  });
});

describe("case details", () => {
  const evidence: CaseEvidence = {
    transaction: { evidence: [
      { evidence_id: "ev:txn:t:decision", snapshot: "decision_time", data: { reason_meanings: { AMOUNT_REVIEW_THRESHOLD: "amount is at or above (>=) the review threshold" } } },
      { evidence_id: "ev:txn:t:decision_features", snapshot: "decision_time", data: null, note: "Decision-time features were not recorded" },
    ] },
    history: { note: "History is retrieved now", evidence: [{ evidence_id: "ev:hist:c:30d", snapshot: "retrieved_now", data: {} }] },
    patterns: { evidence: [] },
  };

  it("shows unavailable scores as Unavailable and separates decision-time from retrieved-now evidence", async () => {
    const api = { case: vi.fn(async () => makeCase()), evidence: vi.fn(async () => evidence), history: vi.fn(async () => []),
      investigations: vi.fn(async () => []), questions: vi.fn(async () => []) };
    renderWithApi(<Routes><Route path="/cases/:caseId" element={<CaseDetail />} /></Routes>, api, `/cases/${CASE}`);
    expect(await screen.findByText("USD 1,000.00")).toBeInTheDocument();
    expect(screen.getAllByText("Unavailable").length).toBeGreaterThanOrEqual(2);
    expect(screen.queryByText("0.0000")).toBeNull();
    expect(screen.getByText(/at or above/)).toBeInTheDocument();
    expect(screen.getByText("Account history").parentElement).toHaveTextContent("Retrieved now");
    expect(screen.getByText("Decision-time features were not recorded")).toBeInTheDocument();
  });

  it("shows an error state when the API fails", async () => {
    const api = { case: vi.fn(async () => { throw new ApiError(404, "Case not found", null, "Case not found"); }),
      evidence: vi.fn(async () => evidence), history: vi.fn(async () => []) };
    renderWithApi(<Routes><Route path="/cases/:caseId" element={<CaseDetail />} /></Routes>, api, `/cases/${CASE}`);
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Not found for this merchant"));
  });
});

describe("transactions", () => {
  it("shows amounts, an unavailable score as Unavailable and a case link only where a case exists", async () => {
    const row = {
      transaction_id: "t1", external_id: "x1", account_id: "acct-1", merchant_category: "travel", occurred_at: null,
      amount_minor: 100000, amount_major: "1000.00", currency: "USD", decision: "review" as const,
      simulated_action: "none" as const, reason_codes: ["AMOUNT_REVIEW_THRESHOLD"], rules_version: "demo-rules-v1",
      model_status: null, fraud_probability: null, decided_at: "2026-11-29T00:00:00Z", case_id: CASE, case_status: "open",
    };
    const allowed = { ...row, transaction_id: "t2", decision: "allow" as const, reason_codes: [], case_id: null,
      case_status: null, amount_minor: 2500, amount_major: "25.00" };
    const transactions = vi.fn(async () => ({ rows: [row, allowed], total: 2 }));
    renderWithApi(<Transactions />, { transactions });
    expect(await screen.findByText("USD 1,000.00")).toBeInTheDocument();
    expect(screen.getAllByText("Unavailable")).toHaveLength(2);
    expect(screen.getByRole("link", { name: "View case" })).toHaveAttribute("href", `/cases/${CASE}`);
    expect(screen.getByText("No case")).toBeInTheDocument();
    expect(transactions).toHaveBeenCalledWith({ decision: undefined, limit: 20, offset: 0 }, expect.anything());
  });
});

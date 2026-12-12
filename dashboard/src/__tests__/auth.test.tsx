import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import type { HistoryRecord } from "../api/types";
import { AuthProvider } from "../auth";
import { Layout } from "../components/Layout";
import { AuditEntry, DispositionPanel, InvestigationPanel, describeLabeller } from "../pages/CaseDetail";
import { Login } from "../pages/Login";
import { makeCase, makeIdentity, renderWithApi } from "./helpers";

afterEach(() => { vi.unstubAllGlobals(); window.history.replaceState(null, "", "/"); });

describe("roles", () => {
  const jobsApi = { investigations: vi.fn().mockResolvedValue([]), startInvestigation: vi.fn() };

  it("hides disposition actions from a viewer", () => {
    renderWithApi(<DispositionPanel item={makeCase()} onChanged={() => {}} onReload={() => {}} />, { dispose: vi.fn() }, "/", "viewer");
    expect(screen.queryByRole("button", { name: "Confirm fraud" })).toBeNull();
    expect(screen.getByText(/Read-only role/)).toBeInTheDocument();
  });

  it("offers disposition actions to an analyst", () => {
    renderWithApi(<DispositionPanel item={makeCase()} onChanged={() => {}} onReload={() => {}} />, { dispose: vi.fn() });
    expect(screen.getAllByRole("button").length).toBeGreaterThanOrEqual(4);
    expect(screen.queryByText(/Read-only role/)).toBeNull();
  });

  it("does not let a viewer start investigations", async () => {
    renderWithApi(<InvestigationPanel caseId="c" onFinished={() => {}} />, jobsApi, "/", "viewer");
    expect(await screen.findByText(/cannot start investigations/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /investigation/i })).toBeNull();
  });
});

describe("attribution", () => {
  const record = (actor: Record<string, unknown>): HistoryRecord => ({
    audit_id: 2, event_type: "case.disposition_changed", created_at: "2026-11-30T10:00:00Z",
    payload: { action: "escalate", note: "", previous: { case_status: "open", analyst_disposition: null, version: 1 },
      current: { case_status: "escalated", analyst_disposition: null, version: 2 }, actor },
  });

  it("names the individual analyst and role", () => {
    renderWithApi(<ol><AuditEntry record={record({ type: "analyst", individual_identity: "ana@example.test", role: "analyst" })} /></ol>, {});
    expect(screen.getByRole("listitem")).toHaveTextContent("By: ana@example.test (analyst)");
  });

  it("keeps historical merchant-key attribution as it was recorded", () => {
    expect(describeLabeller("merchant:demo-merchant-a")).toBe("merchant API key demo-merchant-a (no individual analyst recorded)");
    expect(describeLabeller("analyst:ana@example.test")).toBe("ana@example.test");
  });
});

describe("sign-in", () => {
  it("shows why the analyst was signed out and starts the provider sign-in", async () => {
    window.history.replaceState(null, "", "/cases?sign_in_error=INVALID_STATE");
    const assign = vi.fn();
    vi.stubGlobal("location", { ...window.location, assign, pathname: "/cases", search: "?sign_in_error=INVALID_STATE" });
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({ error: { code: "NOT_SIGNED_IN" } }), { status: 401 })));
    render(<AuthProvider><Login /></AuthProvider>);
    expect(await screen.findByText(/expired or was already used/)).toBeInTheDocument();
    await userEvent.click(await screen.findByRole("button", { name: "Sign in" }));
    expect(assign).toHaveBeenCalledWith(expect.stringMatching(/\/auth\/login\?return_to=%2Fcases$/));
  });

  it("shows the analyst, role and a merchant selector, and signs out with the CSRF token", async () => {
    const identity = { ...makeIdentity(), memberships: [{ merchant_id: "m-a", role: "analyst" as const }, { merchant_id: "m-b", role: "viewer" as const }] };
    const fetchMock = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
    vi.stubGlobal("fetch", fetchMock);
    render(<AuthProvider initial={{ identity }}><MemoryRouter><Layout /></MemoryRouter></AuthProvider>);
    expect(screen.getByText("ana@example.test")).toBeInTheDocument();
    expect(screen.getByLabelText("Role")).toHaveTextContent("analyst");
    await userEvent.selectOptions(screen.getByRole("combobox"), "m-b");
    expect(screen.getByLabelText("Role")).toHaveTextContent("viewer");
    await userEvent.click(screen.getByRole("button", { name: "Sign out" }));
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toMatch(/\/auth\/logout$/);
    expect(new Headers(init.headers).get("X-CSRF-Token")).toBe("csrf");
  });
});

describe("jobs no worker will run", () => {
  it("explains a version mismatch with both version sets", async () => {
    const { JobResult } = await import("../components/JobResult");
    const { makeJob } = await import("./helpers");
    renderWithApi(<JobResult caseId="c" job={makeJob({ status: "queued", versions: {}, waiting_reason: "VERSION_MISMATCH",
      waiting_since: "2026-11-30T10:00:00Z",
      waiting_detail: { requested_versions: { agent_version: "react-agent-v3", prompt_version: "p3" },
        worker_versions: { agent_version: "react-agent-v1", prompt_version: "p1" } } })} />, {});
    const status = screen.getByRole("status");
    expect(status).toHaveTextContent("requested for react-agent-v3 / p3, but the worker runs react-agent-v1 / p1");
    expect(status).toHaveTextContent("An operator must deploy a matching worker or cancel the job");
  });

  it("explains a legacy unversioned question", async () => {
    const { JobResult } = await import("../components/JobResult");
    const { makeJob } = await import("./helpers");
    renderWithApi(<JobResult caseId="c" job={makeJob({ kind: "question", status: "queued", versions: {},
      question: { intent: "guidance", question: "Old question" }, waiting_reason: "LEGACY_UNVERSIONED" })} />, {});
    expect(screen.getByRole("status")).toHaveTextContent("created before versions were recorded");
  });
});

import { readFileSync } from "node:fs";
import { expect, test, type APIRequestContext, type Page } from "@playwright/test";

// Required: E2E_KEY_A and E2E_KEY_B (service keys of two merchants seeded with synthetic data, used only
// to read reference data through the API), E2E_ANALYSTS_FILE (generated Dex analysts, mode 600) and
// E2E_API_URL (the backend the dashboard proxies to). Keys and passwords are never logged.
const KEY_A = process.env.E2E_KEY_A ?? "";
const KEY_B = process.env.E2E_KEY_B ?? "";
const API = process.env.E2E_API_URL ?? "http://127.0.0.1:8001";
const SHOTS = process.env.E2E_SHOTS_DIR ?? "e2e/screenshots";
const ANALYSTS_FILE = process.env.E2E_ANALYSTS_FILE ?? "";

test.skip(!KEY_A || !KEY_B || !ANALYSTS_FILE, "Run through scripts/dashboard_e2e.sh (needs keys and generated analysts)");

type Analyst = { email: string; password: string; merchant: string; role: string };
function analysts(): Record<string, Analyst> {
  const rows = readFileSync(ANALYSTS_FILE, "utf8").split("\n").filter((l) => l && !l.startsWith("#"));
  return Object.fromEntries(rows.map((l) => {
    const [email, password, merchant, role] = l.split("\t");
    return [email.split("@")[0], { email, password, merchant, role }];
  }));
}

/** Sign in through the identity provider's own login form, as an analyst would. */
async function signIn(page: Page, who: "viewer-a" | "analyst-a" | "analyst-b") {
  const analyst = analysts()[who];
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.locator("input[name=login]").fill(analyst.email);
  await page.locator("input[name=password]").fill(analyst.password);
  await page.locator("button[type=submit]").click();
  await expect(page.getByText(analyst.email)).toBeVisible();
  await expect(page.getByLabel("Role")).toHaveText(analyst.role);
}

async function api(request: APIRequestContext, key: string, path: string, init: { method?: string; data?: unknown } = {}) {
  const response = await request.fetch(`${API}${path}`, { method: init.method ?? "GET", data: init.data,
    headers: { "X-API-Key": key, "Content-Type": "application/json" } });
  return { status: response.status(), body: await response.json() };
}

/** A request with the browser's own session cookie (another tab of the same analyst), CSRF token included. */
async function asBrowser(page: Page, path: string, init: { method?: string; data?: unknown } = {}) {
  const who = await (await page.request.get("/api/v1/whoami")).json();
  const response = await page.request.fetch(`/api${path}`, { method: init.method ?? "GET", data: init.data,
    headers: { "X-CSRF-Token": who.csrf_token ?? "", "Content-Type": "application/json" } });
  return { status: response.status(), body: await response.json() };
}

test("analyst journey: overview, queue, case, investigation, question, disposition, conflict", async ({ page, request }) => {
  await page.setViewportSize({ width: 1366, height: 900 });
  await page.goto("/");
  await signIn(page, "analyst-a");
  const overview = (await api(request, KEY_A, "/v1/overview")).body;
  await expect(page.getByRole("heading", { name: "Overview" })).toBeVisible();
  await expect(page.locator(".stat .big").first()).toHaveText(overview.transactions.total.toLocaleString("en-US"));
  await expect(page.getByText("Synthetic data · payment actions are simulated")).toBeVisible();
  await page.screenshot({ path: `${SHOTS}/overview-desktop.png`, fullPage: true });

  // Transactions: totals match the API; allowed transactions have no case; a review row links to its case.
  await page.getByRole("link", { name: "Transactions" }).click();
  await expect(page.getByText(`${overview.transactions.total} transactions`, { exact: false })).toBeVisible();
  await page.getByLabel("decision").selectOption("allow");
  await expect(page.getByText("No case").first()).toBeVisible();
  await page.getByLabel("decision").selectOption("review");
  await page.getByRole("link", { name: "View case" }).first().click();
  await expect(page.getByRole("link", { name: "← Back to transactions" })).toBeVisible();
  await page.getByRole("link", { name: "← Back to transactions" }).click();
  await expect(page).toHaveURL(/transactions\?decision=review/);
  await expect(page.getByRole("heading", { name: "Transactions" })).toBeVisible();
  await expect(page.getByRole("columnheader", { name: "Fraud score" })).toBeVisible();
  await page.setViewportSize({ width: 390, height: 844 });
  await page.screenshot({ path: `${SHOTS}/transactions-narrow.png`, fullPage: true });
  await page.setViewportSize({ width: 1366, height: 900 });

  await page.getByRole("link", { name: "Case queue" }).click();
  await expect(page.getByRole("heading", { name: "Case queue" })).toBeVisible();
  await page.getByLabel("decision").selectOption("block");
  await expect(page).toHaveURL(/\/cases\?decision=block/);
  await expect(page.getByText(/Active filters: decision = Block/)).toBeVisible();
  await page.screenshot({ path: `${SHOTS}/queue-desktop.png`, fullPage: true });
  await page.getByRole("link", { name: "View case" }).first().click();
  await expect(page.locator(".badges")).toContainText("Simulated block");
  await page.getByRole("link", { name: "← Back to queue" }).click();
  await expect(page).toHaveURL(/decision=block/);
  await expect(page.getByLabel("decision")).toHaveValue("block");

  // A review case without an investigation.
  await page.getByLabel("decision").selectOption("review");
  await page.getByLabel("investigation").selectOption("none");
  await page.getByRole("link", { name: "View case" }).first().click();
  const caseId = page.url().split("/cases/")[1];
  await expect(page.getByText("USD 1,000.00").first()).toBeVisible();
  await expect(page.locator(".facts").nth(1)).toContainText("Unavailable");
  await page.screenshot({ path: `${SHOTS}/case-desktop.png`, fullPage: true });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.screenshot({ path: `${SHOTS}/case-narrow.png`, fullPage: true });
  await page.setViewportSize({ width: 1366, height: 900 });

  // Duplicate clicks create one job; the fake provider's output is labelled as such.
  // Two clicks in the same tick (faster than any re-render) must send one request.
  const posts: string[] = [];
  page.on("request", (r) => { if (r.method() === "POST" && r.url().endsWith(`/cases/${caseId}/investigations`)) posts.push(r.url()); });
  await page.getByRole("button", { name: "Start investigation" }).evaluate((b: HTMLButtonElement) => { b.click(); b.click(); });
  await expect(page.locator(".job").first()).toContainText("Completed", { timeout: 60_000 });
  await expect(page.getByText("This is not a model investigation", { exact: false }).first()).toBeVisible();
  const jobs = (await api(request, KEY_A, `/v1/cases/${caseId}/investigations`)).body;
  expect(jobs).toHaveLength(1);
  expect(posts).toHaveLength(1);
  // The API recorded the versions it requested, and the worker that ran the job matches them.
  expect(jobs[0].requested_versions_recorded).toBe(true);
  expect(jobs[0].versions.agent_version).toBe(jobs[0].requested_versions.agent_version);
  await expect(page.getByText("did not use the versions it was requested for")).toHaveCount(0);
  // Citations show readable labels; the full ID and the exact saved JSON stay available.
  const cite = page.locator(".cite").first();
  await expect(cite).not.toContainText("ev:");
  await expect(cite).toHaveAttribute("title", /Inspect cited evidence \(ev:/);
  await cite.click();
  const dialog = page.getByRole("dialog", { name: "Cited evidence" });
  await expect(dialog).toContainText("ID: ev:");
  await dialog.getByText("Raw JSON (exact saved evidence)").click();
  await expect(dialog.locator("pre.json")).toBeVisible();
  await page.screenshot({ path: `${SHOTS}/investigation-desktop.png`, fullPage: true });

  await page.getByLabel("Question").fill("Why was this sent to review?");
  await page.getByRole("button", { name: "Ask" }).click();
  await expect(page.locator(".job").filter({ hasText: "Why was this sent to review?" })).toContainText("Completed",
    { timeout: 60_000 });

  // Disposition with a note (rendered as text), then a conflicting update through the API.
  const note = "E2E synthetic note <b>not bold</b>";
  await page.getByLabel("Note").fill(note);
  await page.getByRole("button", { name: "Confirm fraud" }).click();
  await expect(page.locator(".badges")).toContainText("Confirmed fraud");
  await expect(page.locator(".badges")).toContainText("version 2");
  // The conflicting change comes from the same analyst in another tab (merchant keys cannot change cases).
  const other = await asBrowser(page, `/v1/cases/${caseId}/disposition`, { method: "POST",
    data: { action: "escalate", expected_version: 2 } });
  expect(other.status).toBe(200);
  await page.getByRole("button", { name: "False positive" }).click();
  await expect(page.getByRole("alert")).toContainText("now version 3; you saw version 2");
  await page.getByRole("button", { name: "Load latest" }).click();
  await expect(page.locator(".badges")).toContainText("Escalated");
  await expect(page.locator(".badges")).toContainText("Confirmed fraud");
  const timeline = page.locator(".timeline");
  await expect(timeline).toContainText(`Note: ${note}`);
  await expect(timeline.locator("b")).toHaveCount(0);
  await expect(timeline).toContainText(`By: ${analysts()["analyst-a"].email} (analyst)`);
  await expect(timeline).not.toContainText("merchant API key");
  await expect(timeline).toContainText("No note");  // the API escalation was saved without one
  const history = (await api(request, KEY_A, `/v1/cases/${caseId}/history`)).body;
  const changes = history.filter((h: { event_type: string }) => h.event_type === "case.disposition_changed");
  expect(changes).toHaveLength(2);
  expect(changes[0].payload.note).toBe(note);  // persisted exactly as typed
  // Every change and the investigation request name the individual analyst, not the merchant key.
  const me = analysts()["analyst-a"].email;
  for (const change of changes) expect(change.payload.actor).toMatchObject({ type: "analyst", email: me, role: "analyst" });
  const requested = history.find((h: { event_type: string }) => h.event_type === "investigation.requested");
  expect(requested.payload.requested_by).toMatchObject({ type: "analyst", email: me });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.screenshot({ path: `${SHOTS}/disposition-narrow.png`, fullPage: true });
});

test("failed investigation is shown with its reason (deep link survives sign-in)", async ({ page, request }) => {
  const failed = (await api(request, KEY_A, "/v1/cases?investigation=failed")).body;
  expect(failed.length).toBeGreaterThan(0);
  await page.goto(`/cases/${failed[0].case_id}`);
  await signIn(page, "analyst-a");
  await expect(page).toHaveURL(new RegExp(`/cases/${failed[0].case_id}$`));
  await expect(page.getByText("No investigation provider is configured")).toBeVisible();
  await expect(page.locator(".job").first()).toContainText("Failed");
  await expect(page.getByText("PROVIDER_DISABLED").first()).toBeVisible();
});

test("merchant isolation: an analyst of another merchant cannot open the case", async ({ page, request }) => {
  const own = (await api(request, KEY_A, "/v1/cases?limit=1")).body[0];
  await page.goto(`/cases/${own.case_id}`);
  await signIn(page, "analyst-b");
  await expect(page.getByRole("alert")).toContainText("Not found for this merchant");
  const direct = await asBrowser(page, `/v1/cases/${own.case_id}/disposition`, { method: "POST",
    data: { action: "close", expected_version: own.version } });
  expect(direct.status).toBe(404);
  const asOther = await page.request.get(`/api/v1/cases/${own.case_id}`, { headers: { "X-RiskLens-Merchant": analysts()["analyst-a"].merchant } });
  expect(asOther.status()).toBe(403);  // NOT_A_MEMBER of merchant A
  await page.getByRole("link", { name: "Case queue" }).click();
  await expect(page.getByRole("heading", { name: "Case queue" })).toBeVisible();
  await expect(page.locator(`a[href="/cases/${own.case_id}"]`)).toHaveCount(0);
});

test("viewer can read but not act; the API refuses direct attempts", async ({ page, request }) => {
  const open = (await api(request, KEY_A, "/v1/cases?decision=review&status=open&limit=1")).body[0];
  await page.goto(`/cases/${open.case_id}`);
  await signIn(page, "viewer-a");
  await expect(page.getByText("Read-only role: you can review this case")).toBeVisible();
  await expect(page.getByRole("button", { name: /investigation/i })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Ask" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Confirm fraud" })).toHaveCount(0);
  const dispose = await asBrowser(page, `/v1/cases/${open.case_id}/disposition`, { method: "POST",
    data: { action: "close", expected_version: open.version } });
  expect(dispose.status).toBe(403);
  const start = await asBrowser(page, `/v1/cases/${open.case_id}/investigations`, { method: "POST" });
  expect(start.status).toBe(403);
  await page.screenshot({ path: `${SHOTS}/viewer-case-desktop.png`, fullPage: true });
});

test("sign out revokes the session; the old cookie no longer works", async ({ page, playwright }) => {
  await page.goto("/");
  await signIn(page, "analyst-a");
  const cookie = (await page.context().cookies()).find((c) => c.name === "risklens_session");
  expect(cookie?.httpOnly).toBe(true);
  expect(cookie?.sameSite).toBe("Lax");
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page.getByRole("button", { name: "Sign in" })).toBeVisible();
  const replay = await playwright.request.newContext();
  const old = await replay.get(`${API}/v1/whoami`, { headers: { Cookie: `risklens_session=${cookie!.value}` } });
  expect(old.status()).toBe(401);
  expect((await old.json()).detail.code).toBe("SESSION_EXPIRED");
  await replay.dispose();
});

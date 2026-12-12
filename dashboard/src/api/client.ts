import { config } from "../config";
import type { AnalystIdentity, CaseEvidence, CaseView, DispositionAction, HistoryRecord, Job, Overview, TransactionSummary } from "./types";

/** An HTTP error with the backend's structured detail when present. */
export class ApiError extends Error {
  readonly status: number;
  readonly code: string | null;
  readonly detail: unknown;

  constructor(status: number, message: string, code: string | null, detail: unknown) {
    super(message);
    this.status = status;
    this.code = code;
    this.detail = detail;
  }
}

export interface CaseQuery {
  status?: string;
  decision?: string;
  disposition?: string;
  investigation?: string;
  sort?: string;
  limit?: number;
  offset?: number;
}

export interface ClientOptions {
  /** merchant the analyst acts for (X-RiskLens-Merchant) */
  merchantId?: string | null;
  /** the session's CSRF token, sent on state-changing requests */
  csrfToken?: string | null;
  baseUrl?: string;
  /** called on 401 (signed out or session expired) before the error is thrown */
  onUnauthorized?: (code: string | null) => void;
}

async function parse(response: Response): Promise<unknown> {
  const text = await response.text();
  try {
    return text ? JSON.parse(text) : null;
  } catch {
    return text;
  }
}

function toError(status: number, body: unknown): ApiError {
  const detail = (body as { detail?: unknown } | null)?.detail;
  const code = typeof detail === "object" && detail !== null ? ((detail as { code?: string }).code ?? null) : null;
  const message = typeof detail === "string" ? detail
    : typeof detail === "object" && detail !== null && "message" in detail ? String((detail as { message: unknown }).message)
    : `Request failed (${status})`;
  return new ApiError(status, message, code, detail);
}

/** The signed-in analyst, or null when not signed in or the session expired (401). */
export async function fetchIdentity(baseUrl: string = config.apiBaseUrl): Promise<AnalystIdentity | null> {
  let response: Response;
  try {
    response = await fetch(`${baseUrl.replace(/\/$/, "")}/v1/whoami`, { credentials: "same-origin" });
  } catch {
    throw new ApiError(0, "The API could not be reached. Check that the backend is running.", "NETWORK", null);
  }
  if (response.status === 401) return null;
  const body = await parse(response);
  if (!response.ok) throw toError(response.status, body);
  return body as AnalystIdentity;
}

/** Revoke the session server-side and clear the cookie. */
export async function signOutSession(csrfToken: string, baseUrl: string = config.apiBaseUrl): Promise<void> {
  await fetch(`${baseUrl.replace(/\/$/, "")}/auth/logout`, {
    method: "POST", credentials: "same-origin", headers: { "X-CSRF-Token": csrfToken },
  });
}

/** Where the browser goes to sign in; the API redirects to the identity provider. */
export function signInUrl(returnTo: string, baseUrl: string = config.apiBaseUrl): string {
  return `${baseUrl.replace(/\/$/, "")}/auth/login?return_to=${encodeURIComponent(returnTo)}`;
}

/**
 * API client for a signed-in analyst. Authentication is the HttpOnly session cookie set by the API
 * after OpenID Connect sign-in; the browser never sees a credential. No key or token is stored in
 * localStorage or sessionStorage.
 */
export class RiskLensApi {
  private readonly options: ClientOptions;
  private readonly baseUrl: string;

  constructor(options: ClientOptions = {}) {
    this.options = options;
    this.baseUrl = (options.baseUrl ?? config.apiBaseUrl).replace(/\/$/, "");
  }

  private async request<T>(path: string, init: RequestInit = {}, signal?: AbortSignal): Promise<{ body: T; headers: Headers }> {
    const method = (init.method ?? "GET").toUpperCase();
    const headers: Record<string, string> = { "Content-Type": "application/json" };
    if (this.options.merchantId) headers["X-RiskLens-Merchant"] = this.options.merchantId;
    if (method !== "GET" && this.options.csrfToken) headers["X-CSRF-Token"] = this.options.csrfToken;
    let response: Response;
    try {
      response = await fetch(`${this.baseUrl}${path}`, {
        ...init, signal, credentials: "same-origin", headers: { ...headers, ...(init.headers as Record<string, string> ?? {}) },
      });
    } catch (error) {
      if ((error as Error).name === "AbortError") throw error;
      throw new ApiError(0, "The API could not be reached. Check that the backend is running.", "NETWORK", null);
    }
    const body = await parse(response);
    if (!response.ok) {
      const error = toError(response.status, body);
      if (response.status === 401) this.options.onUnauthorized?.(error.code);
      throw error;
    }
    return { body: body as T, headers: response.headers };
  }

  async health(kind: "live" | "ready"): Promise<{ status: string }> {
    return (await this.request<{ status: string }>(`/health/${kind}`)).body;
  }

  async overview(from?: string, signal?: AbortSignal): Promise<Overview> {
    const query = from ? `?from=${encodeURIComponent(from)}` : "";
    return (await this.request<Overview>(`/v1/overview${query}`, {}, signal)).body;
  }

  async cases(query: CaseQuery, signal?: AbortSignal): Promise<{ rows: CaseView[]; total: number }> {
    const params = new URLSearchParams();
    for (const [key, value] of Object.entries(query)) {
      if (value !== undefined && value !== "") params.set(key, String(value));
    }
    const { body, headers } = await this.request<CaseView[]>(`/v1/cases?${params}`, {}, signal);
    return { rows: body, total: Number(headers.get("X-Total-Count") ?? body.length) };
  }

  async transactions(query: { decision?: string; limit: number; offset: number }, signal?: AbortSignal):
    Promise<{ rows: TransactionSummary[]; total: number }> {
    const params = new URLSearchParams({ limit: String(query.limit), offset: String(query.offset) });
    if (query.decision) params.set("decision", query.decision);
    const { body, headers } = await this.request<TransactionSummary[]>(`/v1/transaction-summaries?${params}`, {}, signal);
    return { rows: body, total: Number(headers.get("X-Total-Count") ?? body.length) };
  }

  async case(caseId: string, signal?: AbortSignal): Promise<CaseView> {
    return (await this.request<CaseView>(`/v1/cases/${caseId}`, {}, signal)).body;
  }

  async evidence(caseId: string, signal?: AbortSignal): Promise<CaseEvidence> {
    return (await this.request<CaseEvidence>(`/v1/cases/${caseId}/evidence`, {}, signal)).body;
  }

  async history(caseId: string, signal?: AbortSignal): Promise<HistoryRecord[]> {
    return (await this.request<HistoryRecord[]>(`/v1/cases/${caseId}/history`, {}, signal)).body;
  }

  async investigations(caseId: string, signal?: AbortSignal): Promise<Job[]> {
    return (await this.request<Job[]>(`/v1/cases/${caseId}/investigations`, {}, signal)).body;
  }

  async questions(caseId: string, signal?: AbortSignal): Promise<Job[]> {
    return (await this.request<Job[]>(`/v1/cases/${caseId}/questions`, {}, signal)).body;
  }

  async job(caseId: string, job: Pick<Job, "job_id" | "kind">, signal?: AbortSignal): Promise<Job> {
    const segment = job.kind === "question" ? "questions" : "investigations";
    return (await this.request<Job>(`/v1/cases/${caseId}/${segment}/${job.job_id}`, {}, signal)).body;
  }

  async jobEvidence(caseId: string, jobId: string, signal?: AbortSignal):
    Promise<{ recorded: boolean; items: Record<string, unknown>; note: string | null }> {
    return (await this.request<{ recorded: boolean; items: Record<string, unknown>; note: string | null }>(
      `/v1/cases/${caseId}/jobs/${jobId}/evidence`, {}, signal)).body;
  }

  /** Idempotent on the backend: repeated calls return the same job. */
  async startInvestigation(caseId: string): Promise<Job> {
    return (await this.request<Job>(`/v1/cases/${caseId}/investigations`, { method: "POST" })).body;
  }

  /** idempotencyKey must stay the same when retrying the same question. */
  async ask(caseId: string, intent: string, question: string, idempotencyKey: string): Promise<Job> {
    return (await this.request<Job>(`/v1/cases/${caseId}/questions`, {
      method: "POST", body: JSON.stringify({ intent, question }), headers: { "Idempotency-Key": idempotencyKey },
    })).body;
  }

  async dispose(caseId: string, action: DispositionAction, expectedVersion: number, note?: string): Promise<CaseView> {
    return (await this.request<CaseView>(`/v1/cases/${caseId}/disposition`, {
      method: "POST", body: JSON.stringify({ action, expected_version: expectedVersion, note: note || null }),
    })).body;
  }
}

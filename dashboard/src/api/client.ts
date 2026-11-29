import { config } from "../config";
import type { CaseEvidence, CaseView, DispositionAction, HistoryRecord, Job, Overview, TransactionSummary, Whoami } from "./types";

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

/**
 * API client. The merchant API key is passed in from memory (React state) for each client;
 * it is never written to localStorage, sessionStorage, cookies or the bundle.
 */
export class RiskLensApi {
  private readonly apiKey: string;
  private readonly baseUrl: string;

  constructor(apiKey: string, baseUrl: string = config.apiBaseUrl) {
    this.apiKey = apiKey;
    this.baseUrl = baseUrl.replace(/\/$/, "");
  }

  private async request<T>(path: string, init: RequestInit = {}, signal?: AbortSignal): Promise<{ body: T; headers: Headers }> {
    let response: Response;
    try {
      response = await fetch(`${this.baseUrl}${path}`, {
        ...init,
        signal,
        headers: { "X-API-Key": this.apiKey, "Content-Type": "application/json", ...(init.headers ?? {}) },
      });
    } catch (error) {
      if ((error as Error).name === "AbortError") throw error;
      throw new ApiError(0, "The API could not be reached. Check that the backend is running.", "NETWORK", null);
    }
    const text = await response.text();
    let body: unknown;
    try {
      body = text ? JSON.parse(text) : null;
    } catch {
      body = text;
    }
    if (!response.ok) {
      const detail = (body as { detail?: unknown } | null)?.detail;
      const code = typeof detail === "object" && detail !== null ? ((detail as { code?: string }).code ?? null) : null;
      const message = typeof detail === "string" ? detail
        : typeof detail === "object" && detail !== null && "message" in detail ? String((detail as { message: unknown }).message)
        : `Request failed (${response.status})`;
      throw new ApiError(response.status, message, code, detail);
    }
    return { body: body as T, headers: response.headers };
  }

  async whoami(): Promise<Whoami> {
    return (await this.request<Whoami>("/v1/whoami")).body;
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

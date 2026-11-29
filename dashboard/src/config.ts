// All service and polling settings come from Vite environment variables (see README).
// No credentials, case IDs or results are configured here.
function intFromEnv(value: string | undefined, fallback: number): number {
  const parsed = Number.parseInt(value ?? "", 10);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : fallback;
}

export const config = {
  apiBaseUrl: import.meta.env.VITE_API_BASE_URL || "/api",
  pollInitialMs: intFromEnv(import.meta.env.VITE_POLL_INITIAL_MS, 1000),
  pollMaxMs: intFromEnv(import.meta.env.VITE_POLL_MAX_MS, 10000),
  pollTimeoutMs: intFromEnv(import.meta.env.VITE_POLL_TIMEOUT_MS, 300000),
  pageSize: Math.min(100, intFromEnv(import.meta.env.VITE_PAGE_SIZE, 20)),  // the API accepts at most 100
};

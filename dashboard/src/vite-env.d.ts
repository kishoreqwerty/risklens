/// <reference types="vite/client" />
interface ImportMetaEnv {
  readonly VITE_API_BASE_URL?: string;
  readonly VITE_POLL_INITIAL_MS?: string;
  readonly VITE_POLL_MAX_MS?: string;
  readonly VITE_POLL_TIMEOUT_MS?: string;
  readonly VITE_PAGE_SIZE?: string;
}

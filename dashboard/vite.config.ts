/// <reference types="vitest/config" />
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// The browser calls /api/... on the dashboard's own origin; Vite proxies to the FastAPI
// backend, so no CORS change or credential is needed in the bundle.
// RISKLENS_API_URL configures the proxy target (default: the local Compose API).
const target = process.env.RISKLENS_API_URL ?? "http://127.0.0.1:8000";
const proxy = { "/api": { target, changeOrigin: true, rewrite: (path: string) => path.replace(/^\/api/, "") } };

export default defineConfig({
  plugins: [react()],
  // A separate writable cache (dependency cache and dev-server lock) lets the e2e script run its own
  // dev server without touching one a developer already has open.
  cacheDir: process.env.RISKLENS_VITE_CACHE_DIR || "node_modules/.vite",
  server: { host: "127.0.0.1", port: 5173, strictPort: true, proxy },
  preview: { host: "127.0.0.1", port: 4173, strictPort: true, proxy },
  test: { environment: "jsdom", setupFiles: ["./src/setupTests.ts"], include: ["src/**/*.test.{ts,tsx}"] },
});

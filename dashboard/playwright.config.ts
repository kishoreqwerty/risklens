import { defineConfig } from "@playwright/test";

// End-to-end journey against a running dashboard and backend (see README: "Dashboard e2e").
// Credentials are passed only through environment variables at run time.
export default defineConfig({
  testDir: "./e2e",
  timeout: 120_000,
  fullyParallel: false,
  workers: 1,
  reporter: [["list"]],
  use: { baseURL: process.env.E2E_BASE_URL ?? "http://127.0.0.1:5173", trace: "off", screenshot: "off", actionTimeout: 15_000 },
});

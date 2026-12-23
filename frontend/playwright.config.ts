import { defineConfig } from "@playwright/test";

// Smoke test against the live compose stack. Real model runs take 30-130 s, so test and expect
// timeouts are generous. Run it from the official Playwright image on the compose network
// (see README, "Frontend"): there the app is http://frontend:5173.
export default defineConfig({
  testDir: "e2e",
  timeout: 300_000,
  expect: { timeout: 240_000 },
  workers: 1,
  retries: 0,
  reporter: [["list"]],
  outputDir: "test-results",
  use: {
    baseURL: process.env.BASE_URL ?? "http://localhost:5173",
    browserName: "chromium",
    viewport: { width: 1440, height: 900 },
    trace: "off",
  },
});

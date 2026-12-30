import { defineConfig } from "@playwright/test";

// Playwright 1.66+ captures full ARIA snapshots (including <input type="password"> values)
// into error-context.md on failure; PLAYWRIGHT_NO_COPY_PROMPT disables the fallback page
// snapshot while keeping terminal error messages, call logs, and stack traces intact.
// Matcher-level snapshots are additionally prevented in unlockConsole() by avoiding
// expect() matchers while the credential input is mounted and scrubbing it on failure.
process.env.PLAYWRIGHT_NO_COPY_PROMPT = "1";

const BASE_URL = process.env.E2E_BASE_URL ?? "http://127.0.0.1:8000";

export default defineConfig({
  testDir: "./e2e",
  fullyParallel: false,
  workers: 1,
  retries: 0,
  timeout: 120_000,
  expect: {
    timeout: 30_000,
  },
  reporter: [["list"]],
  outputDir: "../.cache/browser-evidence/test-results",
  use: {
    baseURL: BASE_URL,
    browserName: "chromium",
    headless: true,
    viewport: { width: 1440, height: 900 },
    acceptDownloads: true,
    ignoreHTTPSErrors: false,
    trace: "off",
    screenshot: "off",
    video: "off",
    actionTimeout: 15_000,
    navigationTimeout: 20_000,
  },
  projects: [
    {
      name: "smoke",
      testMatch: /smoke\.spec\.ts/,
    },
    {
      name: "acceptance",
      testMatch: /acceptance\.spec\.ts/,
    },
    {
      name: "async-regressions",
      testMatch: /async-regressions\.spec\.ts/,
    },
  ],
});

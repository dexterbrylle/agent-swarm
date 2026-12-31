import { defineConfig, devices } from "@playwright/test";

// Browser smoke test of the committed build in src/asw/data/web, served by the real Python server.
export default defineConfig({
  testDir: "./e2e",
  retries: 0,
  forbidOnly: Boolean(process.env.CI),
  workers: 1,
  use: {
    ...devices["Desktop Chrome"],
    // The full browser in headless mode. The default headless shell draws no frames on macOS 27.2,
    // so every click there waits for a "stable" element until it times out.
    channel: "chromium",
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  webServer: {
    command: "uv run python e2e/serve.py",
    // The server picks a free port and a session token; the match becomes process.env.ASW_E2E_URL.
    wait: { stdout: /Open (?<asw_e2e_url>http:\/\/127\.0\.0\.1:\d+\/#[\w-]+)/ },
    gracefulShutdown: { signal: "SIGINT", timeout: 5000 },
  },
});

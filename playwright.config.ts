import { defineConfig, devices } from '@playwright/test'

// The shell list (e2e/shell-spec.ts) runs against the real app: uvicorn serves the
// page on a local port, as a public demo (a notice set, so the key panel shows).
// Nothing here reaches another host.
const port = Number(process.env.E2E_PORT ?? 5299)

export default defineConfig({
  testDir: 'e2e',
  forbidOnly: !!process.env.CI,
  reporter: 'list',
  use: {
    baseURL: `http://127.0.0.1:${port}`,
    trace: 'retain-on-failure',
  },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'] } }],
  webServer: {
    command: `uv run uvicorn llm_pdf_ocr.app:app --host 127.0.0.1 --port ${port}`,
    url: `http://127.0.0.1:${port}/health`,
    env: { PUBLIC_DEMO_NOTICE: 'Public demo: files are deleted after an hour. Do not upload anything private.' },
    // Never reuse: a server already on the port is not ours, and the test would
    // pass or fail against it.
    reuseExistingServer: false,
  },
})
